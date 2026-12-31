"""The daily loop of the strategy backtest, on hand-made bars and with scripted strategies."""

from __future__ import annotations

import functools
import math
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest.sessions import sessions_of
from src.backtest.strategy_backtest import StrategyBacktester, StrategyBacktestResult, TradedStrategy
from src.core.config import SystemConfig
from src.core.const import EXTRA_BARS
from src.core.currency import ExchangeRates, MissingRateError
from src.core.errors import StrategyBacktestError
from src.core.markets import MARKETS
from src.core.position_sizes import Scaled
from src.core.traded_past import DayTerms, HeldLot, HeldPosition, OutsideClose, TradedPast
from src.strategy.base import BaseStrategy
from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.decision import LESS_THAN_ONE_SHARE
from src.strategy.models import PositionView


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

MONDAY = date(2026, 1, 5)
Row = tuple[float, float, float, float]
FLAT: Row = (100.0, 100.5, 99.5, 100.0)
HOLD: dict[str, Any] = {
    "signal": 0,
    "confidence": 0.0,
    "target_position_size": 0.0,
    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 1.0},
}


def want(
    position: float,
    stop: float = 90.0,
    target: float = 120.0,
    limit: float | None = None,
    level: float | None = None,
) -> dict[str, Any]:
    """A signal for this signed position. With *level* the entry waits for that price."""
    return {
        "signal": -1 if position < 0 else 1,
        "confidence": 1.0,
        "target_position_size": abs(float(position)),
        "metadata": {
            "stop_loss_price": stop,
            "take_profit_price": target,
            "limit_price": limit,
            "entry_stop_price": level,
        },
    }


class Scripted(BaseStrategy):
    """Answers with *plan*, which gets the bars."""

    def __init__(self, name: str, plan: Callable[[pd.DataFrame], dict[str, Any]], warmup: int = 1) -> None:
        super().__init__()
        self._name, self._plan, self._warmup = name, plan, warmup
        self.seen: list[pd.DataFrame] = []

    name = property(lambda self: self._name)
    timeframe = property(lambda _self: "1 day")  # type: ignore[assignment]
    min_warmup_bars = property(lambda self: self._warmup)

    def generate_signals(self, data: pd.DataFrame) -> Any:
        self.seen.append(data)
        return self._plan(data)

    def on_fill(self, fill_event: dict[str, object]) -> None:
        pass


def script(*signals: dict[str, Any] | None) -> Callable[[pd.DataFrame], dict[str, Any]]:
    """One answer for each morning of the run, then nothing."""
    answers = iter(signals)
    return lambda _bars: next(answers, None) or HOLD


def weekdays(count: int, first: date = MONDAY) -> list[date]:
    days = (first + timedelta(days=n) for n in range(count * 2))
    return [day for day in days if day.weekday() < 5][:count]


def us(days: Sequence[date]) -> dict[str, Sequence[date]]:
    return {"US": days}


def frame(rows: Sequence[Row], days: Sequence[date] | None = None) -> pd.DataFrame:
    days = days or weekdays(len(rows))
    index = pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days])
    data = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index, dtype="float64")
    data["volume"] = 1_000_000.0
    return data


def config(**risk: Any) -> SystemConfig:
    """No costs and wide limits, so that each test sees only what it is about."""
    limits = {
        "max_position_size": 1e6,
        "per_strategy_max_notional": 1e6,
        "per_strategy_max_contracts": 10_000,
        "concentration_limit_pct": 100.0,
    }
    free = {"rate": 0.0, "minimum": 0.0, "maximum_pct": 0.0}
    return SystemConfig.model_validate(
        {
            "risk": limits | risk,
            "backtest": {"default_slippage_bps": 0, "transaction_costs": {"equities": free}},
        }
    )


def run(
    plan: Callable[[pd.DataFrame], dict[str, Any]],
    rows: Sequence[Row],
    *,
    settings: SystemConfig | None = None,
    equity: str = "100000",
) -> StrategyBacktestResult:
    """Run one strategy on X from the second row on."""
    days = weekdays(len(rows))
    tester = StrategyBacktester(
        settings or config(), ExchangeRates({}), initial_equity=Decimal(equity), currencies=["USD"]
    )
    return tester.run([TradedStrategy(Scripted("one", plan), 1.0, "X")], {"X": frame(rows, days)}, us(days), days[1])


def trades(result: StrategyBacktestResult) -> list[tuple[str, Decimal, Decimal, Decimal, str]]:
    return [(t.side, t.quantity, t.entry_price, t.exit_price, t.exit_reason) for t in result.trades]


def equity(result: StrategyBacktestResult, currency: str = "USD") -> list[Decimal]:
    return [day.equity for day in result.portfolio if day.currency == currency]


# ── Entries ──────────────────────────────────────────────────────────────────


def test_an_entry_without_a_price_fills_at_the_open_only() -> None:
    result = run(script(want(10), None), [FLAT, (101, 103, 100, 102), (103, 104, 103, 104)])
    order = result.signals[0].orders[0]
    assert (order.order_type, order.good_for, order.limit_price) == ("LMT", "OPG", Decimal("102.00"))
    assert (order.filled_quantity, order.fill_price) == (10, 101)
    assert equity(result) == [Decimal(100010), Decimal(100030)]
    assert result.open_positions[0].quantity == 10


def test_an_entry_without_a_price_is_gone_if_the_open_is_too_far_away() -> None:
    result = run(script(want(10)), [FLAT, (102.01, 103, 95, 100)])
    assert result.signals[0].outcome == "submitted"
    assert result.signals[0].orders[0].filled_quantity == 0
    assert result.open_positions == []


def test_an_entry_with_a_price_waits_all_day() -> None:
    result = run(script(want(10, limit=98)), [FLAT, (100, 101, 97, 99)])
    order = result.signals[0].orders[0]
    assert (order.good_for, order.fill_price) == ("DAY", 98)


def test_an_entry_with_a_price_is_gone_the_next_day() -> None:
    result = run(script(want(10, limit=98)), [FLAT, FLAT, (100, 101, 97, 99)])
    assert result.open_positions == []


@pytest.mark.parametrize(("market", "good_for", "bought"), [("LONDON", "DAY", 10), ("US", "OPG", 0)])
def test_an_entry_without_a_price_outlasts_the_open_only_where_there_is_no_opening_limit(
    market: str, good_for: str, bought: int
) -> None:
    """The open is over 2% above the last close, and later the price comes back to the limit of 102."""
    listing = {"X": {"primary_exchange": "LSEETF", "currency": "USD", "market": market}}
    settings = config().model_dump()
    settings["execution"]["listings"] = listing
    free = {"rate": 0.0, "minimum": 0.0, "maximum_pct": 0.0}
    settings["backtest"]["london_costs"] = {"GBP": free, "USD": free}
    rows = [FLAT, (103, 104, 101, 103)]
    days = weekdays(len(rows))
    tester = StrategyBacktester(
        SystemConfig.model_validate(settings), ExchangeRates({}), initial_equity=Decimal(100_000), currencies=["USD"]
    )
    result = tester.run(
        [TradedStrategy(Scripted("one", script(want(10))), 1.0, "X")], {"X": frame(rows, days)}, {market: days}, days[1]
    )
    order = result.signals[0].orders[0]
    assert (order.good_for, order.limit_price) == (good_for, Decimal("102.00"))
    assert order.filled_quantity == bought
    assert order.fill_price == (102 if bought else None)


def test_only_whole_shares_are_traded() -> None:
    assert run(script(want(10.9)), [FLAT, FLAT]).open_positions[0].quantity == 10


# ── Stops and targets ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("day", "exit_price", "reason"),
    [
        ((99, 100, 90, 95), 90, "stop_loss"),
        ((85, 100, 80, 95), 85, "stop_loss"),
        ((101, 121, 100, 119), 120, "take_profit"),
        ((125, 126, 124, 125), 125, "take_profit"),
        ((100, 130, 80, 125), 90, "stop_loss"),  # both on one day: the worse one
    ],
)
def test_brackets_of_a_held_position(day: Row, exit_price: int, reason: str) -> None:
    result = run(script(want(10)), [FLAT, FLAT, day])
    assert trades(result) == [("long", Decimal(10), Decimal(100), Decimal(exit_price), reason)]


def test_brackets_of_a_short_position() -> None:
    plan = script(want(-10, stop=110, target=80), None, want(-10, stop=110, target=80))
    result = run(plan, [FLAT, FLAT, (100, 111, 79, 100), FLAT, (90, 91, 78, 79)])
    assert trades(result) == [
        ("short", Decimal(10), Decimal(100), Decimal(110), "stop_loss"),
        ("short", Decimal(10), Decimal(100), Decimal(80), "take_profit"),
    ]


def test_brackets_work_on_the_day_of_the_entry() -> None:
    assert trades(run(script(want(10)), [FLAT, (100, 101, 89, 95)])) == [("long", 10, 100, 90, "stop_loss")]
    assert trades(run(script(want(10)), [FLAT, (100, 121, 94, 95)])) == [("long", 10, 100, 120, "take_profit")]


def test_the_high_does_not_count_after_an_entry_during_the_day() -> None:
    plan = want(10, limit=98)
    assert trades(run(script(plan), [FLAT, (100, 121, 97, 105)])) == []
    assert trades(run(script(plan), [FLAT, (100, 125, 97, 121)])) == [("long", 10, 98, 120, "take_profit")]
    assert trades(run(script(plan), [FLAT, (100, 121, 89, 105)])) == [("long", 10, 98, 90, "stop_loss")]
    # From the next day on it counts.
    assert trades(run(script(plan), [FLAT, (100, 121, 97, 105), (105, 121, 104, 106)])) == [
        ("long", 10, 98, 120, "take_profit")
    ]


def test_an_open_below_the_stop_buys_and_sells_at_once() -> None:
    assert trades(run(script(want(10)), [FLAT, (85, 95, 84, 94)])) == [("long", 10, 85, 85, "stop_loss")]


def test_each_entry_has_its_own_stop_and_target() -> None:
    plan = script(want(10, stop=90, target=120), want(15, stop=95, target=110))
    result = run(plan, [FLAT, FLAT, FLAT, (100, 101, 94, 100), (100, 121, 99, 100)])
    assert [(t.quantity, t.exit_price, t.exit_reason) for t in result.trades] == [
        (5, 95, "stop_loss"),
        (5, 120, "take_profit"),  # what is left of the first entry
        (5, 120, "take_profit"),
    ]


# ── Exits, reductions, reversals ─────────────────────────────────────────────


def test_a_zero_signal_changes_nothing() -> None:
    result = run(script(want(10), HOLD), [FLAT, FLAT, FLAT])
    assert result.signals[1].outcome == "no_signal"
    assert result.open_positions[0].quantity == 10


def test_the_same_position_again_changes_nothing() -> None:
    result = run(script(want(10), want(10, stop=99)), [FLAT, FLAT, (100, 101, 98, 100)])
    assert result.signals[1].outcome == "no_delta"
    assert result.trades == []


def test_a_wanted_position_of_zero_closes_at_the_open() -> None:
    result = run(script(want(10), want(0)), [FLAT, FLAT, (105, 130, 80, 100)])
    order = result.signals[1].orders[0]
    assert (order.order_type, order.good_for, order.action) == ("MKT", "OPG", "SELL")
    assert trades(result) == [("long", Decimal(10), Decimal(100), Decimal(105), "signal")]


def test_a_reduction_keeps_one_stop_for_the_rest() -> None:
    plan = script(want(10), want(4, stop=95, target=115))
    result = run(plan, [FLAT, FLAT, FLAT, (100, 101, 94, 100)])
    assert trades(result) == [("long", 6, 100, 100, "signal"), ("long", 4, 100, 95, "stop_loss")]


def test_a_reduction_with_unusable_prices_keeps_the_old_stop() -> None:
    plan = script(want(10), want(4, stop=101, target=115))
    result = run(plan, [FLAT, FLAT, FLAT, (100, 101, 89, 100)])
    assert trades(result)[1] == ("long", 4, 100, 90, "stop_loss")


def test_a_reversal_closes_first_and_then_opens() -> None:
    result = run(script(want(10), want(-5, stop=110, target=80)), [FLAT, FLAT, (99, 100, 98, 99)])
    close, entry = result.signals[1].orders
    assert (close.action, close.quantity, close.fill_price) == ("SELL", 10, 99)
    assert (entry.action, entry.quantity, entry.good_for, entry.limit_price) == ("SELL", 5, "DAY", Decimal("98.00"))
    assert entry.fill_price == 99
    assert trades(result) == [("long", 10, 100, 99, "reversal")]
    assert result.open_positions[0].quantity == -5


def test_the_opening_side_of_a_reversal_can_wait_or_be_refused() -> None:
    waits = run(script(want(10), want(-5, stop=110, target=80)), [FLAT, FLAT, (97, 99, 96, 98)])
    assert waits.signals[1].orders[1].fill_price == 98
    refused = run(script(want(10), want(-5, stop=90, target=80)), [FLAT, FLAT, FLAT])
    assert refused.signals[1].outcome == "submitted"
    assert refused.signals[1].orders[1].refused == "invalid_bracket_prices"
    assert refused.open_positions == []


# ── Limits ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("risk", "signal", "reason"),
    [
        ({"concentration_limit_pct": 0.5}, want(10), "concentration_limit"),
        ({}, want(1001), "concentration_limit"),
        ({}, want(10, limit=102.01), "price_cap_exceeded"),
        ({"max_position_size": 99.0}, want(10), "less_than_one_share"),
        ({}, want(0.5), None),
        ({}, want(10, stop=102), "invalid_bracket_prices"),
        ({}, want(10, target=101.99), "invalid_bracket_prices"),
    ],
)
def test_refusals(risk: dict[str, Any], signal: dict[str, Any], reason: str | None) -> None:
    result = run(script(signal), [FLAT, FLAT], settings=config(**risk))
    record = result.signals[0]
    assert (record.outcome, record.reason) == (("rejected", reason) if reason else ("no_delta", None))
    assert result.open_positions == []


@pytest.mark.parametrize(
    "risk",
    [{"per_strategy_max_contracts": 7}, {"max_position_size": 799.0}, {"per_strategy_max_notional": 700.0}],
)
def test_an_order_above_the_size_limit_is_shortened(risk: dict[str, Any]) -> None:
    result = run(script(want(10)), [FLAT, FLAT], settings=config(**risk))
    assert result.signals[0].wanted == 10
    assert result.open_positions[0].quantity == 7


def two(first: dict[str, Any], second: dict[str, Any], weights: tuple[float, float], **risk: Any) -> list[str | None]:
    """The reasons that two strategies on one symbol get on the same morning."""
    days = weekdays(2)
    items = [
        TradedStrategy(Scripted("first", script(first)), weights[0], "X"),
        TradedStrategy(Scripted("second", script(second)), weights[1], "X"),
    ]
    tester = StrategyBacktester(config(**risk), ExchangeRates({}), initial_equity=Decimal(10_000), currencies=["USD"])
    return [record.reason for record in tester.run(items, {"X": frame([FLAT, FLAT])}, us(days), days[1]).signals]


def test_orders_of_the_same_morning_count_for_the_concentration() -> None:
    refused = "concentration_limit, already used by first"
    assert two(want(20), want(20), (0.5, 0.5), concentration_limit_pct=30.0) == [None, refused]


def test_each_strategy_has_its_own_capital() -> None:
    assert two(want(60), want(40), (0.5, 0.5)) == ["insufficient_capital", None]


# ── The limit on one foreign currency ────────────────────────────────────────

_LONDON = {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}


def limited(
    plan: Callable[[pd.DataFrame], dict[str, Any]],
    rows: Sequence[Row],
    pct: float,
    *,
    symbol: str = "X",
    listing: dict[str, str] | None = None,
) -> StrategyBacktestResult:
    """An account of 10,000 pounds, with a pound at 2 dollars."""
    settings = config(max_currency_exposure_pct=pct).model_dump()
    if listing is not None:
        settings["execution"]["listings"] = {symbol: listing}
    days = weekdays(len(rows))
    market = "US" if listing is None else listing["market"]
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(days, Decimal(2))})
    tester = StrategyBacktester(
        SystemConfig.model_validate(settings), rates, initial_equity=Decimal(10_000), currencies=["GBP", "USD"]
    )
    return tester.run(
        [TradedStrategy(Scripted("one", plan), 1.0, symbol)],
        {symbol: frame(rows, days)},
        {market: days},
        days[1],
        price_currencies={symbol: listing["currency"]} if listing is not None else None,
    )


@pytest.mark.parametrize(("pct", "reason"), [(10.0, None), (9.99, "currency_exposure_limit")])
def test_the_currency_limit_refuses_the_entry(pct: float, reason: str | None) -> None:
    """20 shares at 100 dollars are 1,000 pounds, a tenth of the equity."""
    record = limited(script(want(20)), [FLAT, FLAT], pct).signals[0]
    assert (record.outcome, record.reason) == (("rejected", reason) if reason else ("submitted", None))
    assert record.orders[0].refused == reason
    assert record.orders[0].filled_quantity == (0 if reason else 20)


@pytest.mark.parametrize(
    ("listing", "refused"),
    [(_LONDON | {"exposure": "USD"}, True), (_LONDON, False)],
    ids=["holds-dollar-shares", "holds-pound-shares"],
)
def test_the_currency_limit_goes_by_what_a_fund_holds(listing: dict[str, str], refused: bool) -> None:
    """20 shares at 100 pounds are a fifth of the equity."""
    record = limited(script(want(20)), [FLAT, FLAT], 10.0, symbol="VUAG", listing=listing).signals[0]
    assert record.reason == ("currency_exposure_limit" if refused else None)


def test_exits_pass_above_the_currency_limit() -> None:
    """The price rises to 120, so the 20 shares are 12% and one more would be 12.6%."""
    risen = (120.0, 120.5, 119.5, 120.0)
    plan = script(want(20, target=200), None, want(21, target=200), want(0))
    result = limited(plan, [FLAT, FLAT, risen, risen, risen], 10.5)
    records = result.signals
    assert [(records[n].outcome, records[n].reason) for n in (0, 2, 3)] == [
        ("submitted", None),
        ("rejected", "currency_exposure_limit"),
        ("submitted", None),
    ]
    assert result.open_positions == []


def test_orders_of_the_same_morning_count_for_the_currency_limit() -> None:
    """20 shares each of two symbols are 2,000 pounds together."""
    days = weekdays(2)
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(days, Decimal(2))})
    items = [
        TradedStrategy(Scripted("first", script(want(20))), 0.5, "X"),
        TradedStrategy(Scripted("second", script(want(20))), 0.5, "Y"),
    ]
    bars = {symbol: frame([FLAT, FLAT]) for symbol in "XY"}
    for pct, expected in ((20.0, [None, None]), (19.99, [None, "currency_exposure_limit, already used by first"])):
        tester = StrategyBacktester(
            config(max_currency_exposure_pct=pct), rates, initial_equity=Decimal(10_000), currencies=["GBP"]
        )
        items = [replace(item, strategy=Scripted(item.name, script(want(20)))) for item in items]
        assert [record.reason for record in tester.run(items, bars, us(days), days[1]).signals] == expected, pct


# ── Universe strategies ──────────────────────────────────────────────────────


class Basket(BaseUniverseStrategy):
    """Answers with the next of *targets*, and with the last one from then on."""

    def __init__(
        self,
        *targets: dict[str, float],
        symbols: str = "XYZ",
        limits: dict[str, float] | None = None,
        stops: dict[str, float] | None = None,
    ) -> None:
        self._symbols, self._targets, self._limits = list(symbols), list(targets), limits or {}
        self._stops = stops or {}
        self.seen: list[dict[str, pd.DataFrame]] = []
        super().__init__()

    name = property(lambda _self: "basket")
    universe_symbols = property(lambda self: self._symbols)
    rebalance_frequency = property(lambda _self: "daily")  # type: ignore[assignment]
    min_warmup_bars = property(lambda _self: 1)

    def generate_portfolio(self, universe_data: dict[str, pd.DataFrame]) -> Any:
        self.seen.append(universe_data)
        target = self._targets.pop(0) if len(self._targets) > 1 else self._targets[0]
        return {
            "positions": target,
            "confidence": 1.0,
            "metadata": {},
            "limit_prices": self._limits,
            "entry_stop_prices": {symbol: price for symbol, price in self._stops.items() if symbol in target},
        }

    def on_fill(self, fill_event: dict[str, object]) -> None:
        pass


class TwoBasket(Basket):
    universe_symbols = property(lambda _self: ["X", "Y"])


def run_basket(
    basket: Basket, rows: dict[str, list[Row]], settings: SystemConfig | None = None, weight: float = 1.0
) -> StrategyBacktestResult:
    """Run it from the second row on, with 10,000 dollars."""
    days = weekdays(max(len(prices) for prices in rows.values()))
    bars = {symbol: frame(prices, days[: len(prices)]) for symbol, prices in rows.items()}
    tester = StrategyBacktester(
        settings or config(), ExchangeRates({}), initial_equity=Decimal(10_000), currencies=["USD"]
    )
    return tester.run([TradedStrategy(basket, weight)], bars, us(days), days[1])


def held(result: StrategyBacktestResult) -> dict[str, Decimal]:
    return {position.symbol: position.quantity for position in result.open_positions}


def outcomes(result: StrategyBacktestResult, day: date) -> list[tuple[str | None, str, Decimal | None]]:
    return [(s.symbol, s.outcome, s.wanted) for s in result.signals if s.day == day]


def test_a_basket_buys_whole_shares_by_weight_without_brackets() -> None:
    result = run_basket(Basket({"X": 0.5, "Y": 0.255}), {s: [FLAT, FLAT, (100, 130, 70, 100)] for s in "XYZ"})
    assert held(result) == {"X": 50, "Y": 25}
    assert result.trades == []
    assert outcomes(result, weekdays(3)[2]) == [(None, "no_signal", None)]


@pytest.mark.parametrize("basket_first", [True, False])
def test_the_order_of_the_list_decides_who_gets_the_rest_of_a_limit(basket_first: bool) -> None:
    """Both want 2,000 dollars of X, and 3,000 are allowed. The kind of a strategy does not count."""
    days = weekdays(2)
    items = [
        TradedStrategy(Scripted("single", script(want(20))), 0.5, "X"),
        TradedStrategy(TwoBasket({"X": 0.4}), 0.5),
    ]
    first, second = reversed(items) if basket_first else items
    tester = StrategyBacktester(
        config(concentration_limit_pct=30.0), ExchangeRates({}), initial_equity=Decimal(10_000), currencies=["USD"]
    )
    bars = {symbol: frame([FLAT, FLAT]) for symbol in "XY"}
    result = tester.run([first, second], bars, us(days), days[1])
    assert [(record.strategy, record.outcome, record.reason) for record in result.signals] == [
        (first.name, "submitted", None),
        (second.name, "rejected", f"concentration_limit, already used by {first.name}"),
    ]


def test_buys_wait_for_the_money_from_the_sells() -> None:
    basket = Basket({"X": 1.0}, {"Y": 1.0})
    result = run_basket(basket, {"X": [FLAT, FLAT, (90, 91, 89, 90)], "Y": [FLAT] * 3, "Z": [FLAT] * 3})
    assert outcomes(result, weekdays(3)[2]) == [
        ("X", "submitted", 0),
        ("Y", "waiting", 100),
        ("Y", "submitted", 90),  # X opened lower, so there is money for 90 only
    ]
    assert held(result) == {"Y": 90}


def test_a_symbol_that_leaves_the_target_is_sold_and_one_without_data_is_kept() -> None:
    basket = Basket({"X": 0.3, "Y": 0.3}, {})
    loose = config().model_dump()
    loose["execution"]["min_fresh_data_pct"] = 50.0
    rows = {"X": [FLAT] * 4, "Y": [FLAT, FLAT], "Z": [FLAT] * 4}
    result = run_basket(basket, rows, SystemConfig.model_validate(loose))
    assert held(result) == {"Y": 30}
    assert [(trade.symbol, trade.exit_day) for trade in result.trades] == [("X", weekdays(3)[2])]


def test_a_basket_without_enough_data_does_not_trade() -> None:
    result = run_basket(Basket({"X": 1.0}), {"X": [FLAT] * 3, "Y": [FLAT], "Z": [FLAT] * 3})
    assert result.signals[1].outcome == "missed"
    assert result.signals[1].reason == "only 2 of 3 symbols have the close of 2026-01-06, and it needs 90%"


def test_symbols_outside_the_universe_are_ignored() -> None:
    assert held(run_basket(Basket({"X": 0.1, "Q": 0.5}), {s: [FLAT, FLAT] for s in "XYZ"})) == {"X": 10}


def test_a_basket_can_have_its_own_prices_and_brackets() -> None:
    settings = config().model_dump()
    settings["execution"]["universe_bracket_overrides"] = {"basket": {"bracket_policy": "atr_bracket", "atr_period": 2}}
    quiet: Row = (100, 101, 99, 100)  # an average range of 2, so the stop is 4 below and the target 6 above
    basket = Basket({}, {}, {"X": 0.1}, limits={"X": 99.5})
    days = [quiet] * 3 + [(100, 101, 99, 100), (100, 100.5, 95, 97)]
    result = run_basket(basket, {"X": days, "Y": [quiet] * 5, "Z": [quiet] * 5}, SystemConfig.model_validate(settings))
    entry = next(s for s in result.signals if s.orders).orders[0]
    assert (entry.limit_price, entry.good_for, entry.fill_price) == (Decimal("99.50"), "DAY", Decimal("99.50"))
    assert entry.brackets == (Decimal(96), Decimal(106))


def test_a_basket_may_hold_symbols_in_pounds_and_dollars() -> None:
    days = weekdays(3)
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(days, Decimal(2))})
    tester = StrategyBacktester(config(), rates, initial_equity=Decimal(10_000), currencies=["GBP", "USD"])
    bars = {s: frame([FLAT] * 3, days) for s in "XYZ"}
    result = tester.run(
        [TradedStrategy(Basket({"X": 0.4, "Y": 0.4}), 1.0)], bars, us(days), days[1], price_currencies={"Y": "GBP"}
    )
    # 4,000 pounds each: X costs 100 dollars, which are 50 pounds, and Y costs 100 pounds
    assert held(result) == {"X": 80, "Y": 40}
    assert {position.symbol: position.currency for position in result.open_positions} == {"X": "USD", "Y": "GBP"}
    assert equity(result, "GBP") == [Decimal(10_000), Decimal(10_000)]
    assert equity(result, "USD") == [Decimal(20_000), Decimal(20_000)]
    assert [day.exposure for day in result.portfolio if day.currency == "GBP"][-1] == 8_000


def test_the_limits_of_a_basket_count_each_currency_once() -> None:
    days = weekdays(2)
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(days, Decimal(2))})
    settings = config(per_strategy_max_notional=5_000.0)
    tester = StrategyBacktester(settings, rates, initial_equity=Decimal(10_000), currencies=["GBP"])
    bars = {s: frame([FLAT] * 2, days) for s in "XY"}
    result = tester.run(
        [TradedStrategy(TwoBasket({"X": 0.4, "Y": 0.6}), 1.0)], bars, us(days), days[1], price_currencies={"Y": "GBP"}
    )
    # An order is at most 5,000 pounds: 4,000 of X passes whole, 6,000 of Y is shortened
    assert held(result) == {"X": 80, "Y": 50}


# ── Closing rules, shares of the capital and other symbols ───────────────────


class Ruled(Scripted):
    """Closes on the days that *closes* names, and notes the position that it is told of."""

    def __init__(
        self,
        plan: Callable[[pd.DataFrame], dict[str, Any]],
        closes: Callable[[PositionView], str | None],
        extra: Sequence[str] = (),
    ) -> None:
        super().__init__("one", plan)
        self._closes, self._extra = closes, list(extra)
        self.told: list[PositionView] = []
        self.others: list[pd.DataFrame] = []

    extra_symbols = property(lambda self: self._extra)  # type: ignore[assignment]

    def exit_reason(self, data: pd.DataFrame) -> str | None:
        assert self.position is not None
        self.told.append(self.position)
        return self._closes(self.position)

    def generate_signals(self, data: pd.DataFrame) -> Any:
        self.others += self.other_bars.values()
        return super().generate_signals(data)


def run_ruled(
    strategy: Ruled, rows: Sequence[Row], extra: dict[str, pd.DataFrame] | None = None
) -> StrategyBacktestResult:
    days = weekdays(len(rows))
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(100_000), currencies=["USD"])
    return tester.run([TradedStrategy(strategy, 1.0, "X")], {"X": frame(rows, days)} | (extra or {}), us(days), days[1])


def share(side: int, part: float) -> dict[str, Any]:
    """A signal for this part of the capital."""
    stop, target = (90, 120) if side > 0 else (120, 60)
    return want(side, stop=stop, target=target) | {"capital_share": part}


def test_a_closing_rule_sells_at_the_next_open_for_its_own_reason() -> None:
    strategy = Ruled(script(want(10), None, want(5)), lambda held: "two sessions" if held.sessions_held == 2 else None)
    result = run_ruled(strategy, [FLAT, (101, 102, 100, 101), FLAT, (104, 105, 103, 104), FLAT])
    assert trades(result) == [("long", 10, 101, 104, "two sessions")]
    assert strategy.told == [PositionView("long", 10.0, 101.0, 1), PositionView("long", 10.0, 101.0, 2)]
    closing = result.signals[2]
    assert (closing.signal, closing.wanted, closing.outcome) == (None, 0, "submitted")
    assert [(o.order_type, o.good_for, o.exit_reason) for o in closing.orders] == [("MKT", "OPG", "two sessions")]
    assert result.open_positions[0].quantity == 5  # the new signal of the morning after


def test_a_share_of_the_capital_buys_whole_shares_once() -> None:
    result = run(script(share(1, 0.25), share(1, 0.25), share(-1, 0.1)), [FLAT, FLAT, (80, 81, 79, 80), FLAT])
    # The second signal wants the same side, so it changes nothing at the lower price.
    assert [record.outcome for record in result.signals] == ["submitted", "no_delta", "submitted"]
    assert [record.wanted for record in result.signals[:2]] == [250, 250]
    # The capital is now 100,000 less 250 times 20 from the stop, and the last close is 80.
    assert result.signals[2].wanted == -118


def test_a_share_that_buys_less_than_one_share_is_skipped() -> None:
    result = run(script(share(1, 0.0005)), [FLAT, FLAT])
    assert (result.signals[0].outcome, result.signals[0].reason) == ("skipped", LESS_THAN_ONE_SHARE)


def test_the_bars_of_another_symbol_end_at_the_same_close() -> None:
    days = weekdays(4)
    strategy = Ruled(script(), lambda _held: None, ["M"])
    result = run_ruled(strategy, [FLAT] * 4, {"M": frame([(n, n, n, n) for n in range(100, 104)], days)})
    assert [bars.index[-1].date() for bars in strategy.others] == days[:3]
    assert result.trades == []


def test_a_day_without_the_other_symbol_is_missed() -> None:
    days = weekdays(3)
    result = run_ruled(Ruled(script(), lambda _held: None, ["M"]), [FLAT] * 3, {"M": frame([FLAT], days[:1])})
    assert [record.reason for record in result.signals] == [None, f"no daily bar of M for {days[1]}"]


def test_the_traded_symbol_cannot_be_another_symbol_too() -> None:
    with pytest.raises(StrategyBacktestError, match="names X as a symbol that it does not trade"):
        run_ruled(Ruled(script(), lambda _held: None, ["X"]), [FLAT] * 2)


# ── What a strategy sees, and when ───────────────────────────────────────────


def test_a_strategy_sees_what_live_shows_it() -> None:
    rows = [(100.0 + n, 101.0 + n, 99.0 + n, 100.5 + n) for n in range(80)]
    days = weekdays(80)
    strategy = Scripted("one", script(), warmup=5)
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(1000), currencies=["USD"])
    result = tester.run([TradedStrategy(strategy, 1.0, "X")], {"X": frame(rows, days)}, us(days), days[0])
    outcomes = [record.outcome for record in result.signals]
    assert outcomes == ["missed"] * 5 + ["no_signal"] * 75
    assert result.signals[4].reason == "it needs 5 daily bars and there are 4"
    newest = strategy.seen[-1]
    assert len(newest) == 5 + EXTRA_BARS
    assert newest.index[-1] == pd.Timestamp(days[-2], tz="UTC")
    assert list(newest.columns) == ["open", "high", "low", "close", "volume", "synthetic"]
    assert str(newest.index.dtype) == "datetime64[ns, UTC]"


def test_weekly_strategies_run_on_the_first_session_of_the_week() -> None:
    days = [day for day in weekdays(15) if day != date(2026, 1, 12)]  # a holiday on a Monday
    strategy = Scripted("one", script())
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(1000), currencies=["USD"])
    items = [TradedStrategy(strategy, 1.0, "X", schedule="weekly")]
    result = tester.run(items, {"X": frame([FLAT] * len(days), days)}, us(days), days[0])
    assert [record.day for record in result.signals] == [date(2026, 1, 5), date(2026, 1, 13), date(2026, 1, 19)]


def test_later_bars_change_nothing_before_them() -> None:
    def follow(bars: pd.DataFrame) -> dict[str, Any]:
        close = float(bars["close"].iloc[-1])
        up = len(bars) > 1 and close > float(bars["close"].iloc[-2])
        return want(10 if up else -10, stop=close * (0.97 if up else 1.03), target=close * (1.05 if up else 0.95))

    rows = [
        (100 + 3 * math.sin(n), 104 + 3 * math.sin(n), 96 + 3 * math.sin(n), 101 + 3 * math.cos(n)) for n in range(40)
    ]
    whole, changed = run(follow, rows), run(follow, rows[:25] + [(50.0, 60.0, 40.0, 55.0)] * 15)
    cut = weekdays(40)[25]
    assert len(whole.trades) > 5
    for one, other in ((whole.portfolio, changed.portfolio), (whole.signals, changed.signals)):
        assert [entry for entry in one if entry.day < cut] == [entry for entry in other if entry.day < cut]
    assert run(follow, rows) == whole


def test_a_missing_bar_is_reported_and_nothing_trades() -> None:
    days = weekdays(5)
    bars = frame([FLAT, FLAT, (100, 100, 80, 100), FLAT, FLAT], days)
    bars.iloc[2, 3] = float("nan")
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(10_000), currencies=["USD"])
    plan = script(want(10), want(20), want(20))
    result = tester.run([TradedStrategy(Scripted("one", plan), 1.0, "X")], {"X": bars}, us(days), days[1])
    assert [(finding.symbol, finding.day) for finding in result.findings] == [("X", days[2])]
    assert [record.outcome for record in result.signals] == ["submitted", "submitted", "missed", "submitted"]
    assert result.signals[2].reason == f"no daily bar for {days[2]}"
    assert result.signals[1].orders[0].filled_quantity == 0
    assert result.trades == []
    assert result.open_positions[0].quantity == 20


def test_the_day_after_a_jump_is_skipped_but_stops_work_on() -> None:
    crash: Row = (100, 100, 60, 61)
    rows = [FLAT, FLAT, FLAT, crash, (61, 62, 60, 61), (61, 62, 60, 61)]
    days = weekdays(6)

    def plan(data: pd.DataFrame) -> dict[str, Any]:
        close = data["close"].iloc[-1]
        return want(10, stop=close * 0.9, target=close * 1.2)

    def trade(accepted: list[tuple[str, date]]) -> StrategyBacktestResult:
        tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(10_000), currencies=["USD"])
        item = TradedStrategy(Scripted("one", plan), 1.0, "X")
        return tester.run([item], {"X": frame(rows, days)}, us(days), days[1], accepted_jumps=accepted)

    result = trade([])
    assert [(finding.day, finding.kind) for finding in result.findings] == [(days[3], "jump")]
    assert [record.outcome for record in result.signals] == ["submitted", "no_delta", "no_delta", "missed", "submitted"]
    assert result.signals[3].reason == (
        f"daily bars to check: X moved by -40% on {days[3]}, and more than 25% may be wrong data"
    )
    assert (result.trades[0].exit_day, result.trades[0].exit_reason) == (days[3], "stop_loss")

    assert [record.outcome for record in trade([("X", days[3])]).signals][3] == "submitted"


def test_one_symbol_with_a_jump_stops_the_whole_basket() -> None:
    rows: dict[str, list[Row]] = {"X": [FLAT] * 4, "Y": [FLAT, FLAT, (100, 140, 100, 140), FLAT], "Z": [FLAT] * 4}
    result = run_basket(Basket({"X": 0.5}, {"X": 0.2}), rows)
    assert [(record.symbol, record.outcome) for record in result.signals] == [
        ("X", "submitted"),
        ("X", "submitted"),
        (None, "missed"),
    ]
    assert "Y moved by +40%" in str(result.signals[2].reason)


# ── Costs, currencies, limits of the account ─────────────────────────────────


def test_costs_are_taken_from_the_settings() -> None:
    costly = config().model_dump()
    costly["backtest"]["default_slippage_bps"] = 10
    costly["backtest"]["transaction_costs"] = {"equities": {"rate": 0.01, "minimum": 1.0, "maximum_pct": 0.5}}
    result = run(script(want(200), want(0)), [FLAT, FLAT, FLAT], settings=SystemConfig.model_validate(costly))
    trade = result.trades[0]
    assert (trade.entry_price, trade.exit_price, trade.commission) == (Decimal("100.1"), Decimal("99.9"), Decimal(4))
    assert equity(result)[-1] == Decimal(100_000) - 40 - 4


@pytest.mark.parametrize(
    ("symbol", "shares", "commission"),
    [
        ("X", 10, "2"),  # no listing: the US costs, here 1.00 each way
        ("CSPX", 10, "8"),  # the London minimum of 4.00 dollars each way
        ("VUAG", 10, "6"),  # 3.00 pounds each way
        ("VUAG", 1000, "100"),  # 0.05% of 100,000 pounds each way
    ],
)
def test_costs_are_those_of_the_market_and_currency_of_the_symbol(symbol: str, shares: int, commission: str) -> None:
    settings = config().model_dump()
    settings["backtest"]["transaction_costs"] = {"equities": {"rate": 0.0, "minimum": 1.0, "maximum_pct": 0.0}}
    settings["execution"]["listings"] = {
        "CSPX": {"primary_exchange": "LSEETF", "currency": "USD", "market": "LONDON"},
        "VUAG": {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"},
    }
    days = weekdays(3)
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(days, Decimal("1.25"))})
    tester = StrategyBacktester(
        SystemConfig.model_validate(settings), rates, initial_equity=Decimal(1_000_000), currencies=["GBP"]
    )
    result = tester.run(
        [TradedStrategy(Scripted("one", script(want(shares), want(0))), 1.0, symbol)],
        {symbol: frame([FLAT] * 3, days)},
        {"LONDON" if symbol != "X" else "US": days},
        days[1],
        price_currencies={symbol: "GBP"} if symbol == "VUAG" else None,
    )
    assert result.trades[0].commission == Decimal(commission)


def test_profit_is_split_and_reported_in_both_currencies() -> None:
    days = weekdays(3)
    rates = ExchangeRates(
        {("GBP", "USD"): {days[0]: Decimal("1.25"), days[1]: Decimal("1.25"), days[2]: Decimal("1.28")}}
    )
    tester = StrategyBacktester(config(), rates, initial_equity=Decimal(1000))
    plan = script(want(10), want(0))
    result = tester.run(
        [TradedStrategy(Scripted("one", plan), 1.0, "X")],
        {"X": frame([FLAT, FLAT, (110, 111, 109, 110)])},
        us(days),
        days[1],
    )
    trade = result.trades[0]
    assert trade.profits["GBP"].price == 80
    assert trade.profits["GBP"].total == Decimal(1100) / Decimal("1.28") - Decimal(1000) / Decimal("1.25")
    assert (trade.profits["USD"].price, trade.profits["USD"].currency) == (100, 0)
    assert equity(result, "GBP")[-1] == 1000 + trade.profits["GBP"].total
    assert equity(result, "USD") == [Decimal(1250), Decimal(1350)]


def test_limits_in_dollars_are_converted() -> None:
    days = weekdays(2)
    rates = ExchangeRates({("GBP", "USD"): {days[0]: Decimal(2)}})
    tester = StrategyBacktester(config(), rates, initial_equity=Decimal(1000))
    bars = {"X": frame([FLAT, FLAT])}
    enough = tester.run([TradedStrategy(Scripted("one", script(want(20))), 1.0, "X")], bars, us(days), days[1])
    assert enough.signals[0].reason is None
    too_much = tester.run([TradedStrategy(Scripted("one", script(want(21))), 1.0, "X")], bars, us(days), days[1])
    assert too_much.signals[0].reason == "concentration_limit"


def test_no_exchange_rate_fails_the_run() -> None:
    days = weekdays(2)
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(1000))
    with pytest.raises(MissingRateError):
        tester.run([TradedStrategy(Scripted("one", script()), 1.0, "X")], {"X": frame([FLAT, FLAT])}, us(days), days[1])


def test_the_days_on_which_live_would_stop_are_marked_and_the_run_goes_on() -> None:
    settings = config(daily_loss_limit=1500.0, kill_switch_max_drawdown_pct=2.0)
    rows = [FLAT, FLAT, (99, 99, 99, 99), (97.5, 97.5, 97.5, 97.5), (95.5, 96, 95, 95.5), FLAT]
    result = run(script(want(1000, stop=50)), rows, settings=settings)
    days = weekdays(6)
    assert result.loss_limit_day == days[3]
    assert result.kill_switch_day == days[3]
    assert len(result.portfolio) == 5


# ── Failures ─────────────────────────────────────────────────────────────────


def test_a_failing_strategy_fails_the_run() -> None:
    def broken(_bars: pd.DataFrame) -> dict[str, Any]:
        raise ZeroDivisionError("oops")

    with pytest.raises(StrategyBacktestError, match="one failed on 2026-01-06: ZeroDivisionError: oops"):
        run(broken, [FLAT, FLAT])
    with pytest.raises(StrategyBacktestError, match="one returned an invalid answer on 2026-01-06"):
        run(lambda _bars: {"signal": 5}, [FLAT, FLAT])


def test_impossible_requests_are_refused() -> None:
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(1000), currencies=["USD"])
    one = TradedStrategy(Scripted("one", script()), 0.6, "X")
    with pytest.raises(StrategyBacktestError, match=r"one is listed twice; the weights add up to more than 1"):
        tester.run([one, one], {"X": frame([FLAT])}, us(weekdays(1)), MONDAY)
    with pytest.raises(StrategyBacktestError, match="no strategy"):
        tester.run([], {}, us(weekdays(1)), MONDAY)


def test_a_run_can_be_stopped() -> None:
    days = weekdays(5)
    seen: list[date] = []

    def progress(day: date) -> bool:
        seen.append(day)
        return len(seen) < 2

    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(1000), currencies=["USD"])
    items = [TradedStrategy(Scripted("one", script()), 1.0, "X")]
    result = tester.run(items, {"X": frame([FLAT] * 5)}, us(days), days[1], progress)
    assert result.stopped
    assert seen == days[1:3]
    assert len(result.portfolio) == 2


# ── Always ───────────────────────────────────────────────────────────────────


@st.composite
def market(draw: st.DrawFn) -> list[Row]:
    rows = []
    close = 100.0
    for _ in range(12):
        open_ = close * draw(st.floats(0.93, 1.07))
        close = open_ * draw(st.floats(0.93, 1.07))
        high = max(open_, close) * draw(st.floats(1.0, 1.05))
        low = min(open_, close) * draw(st.floats(0.95, 1.0))
        rows.append(tuple(round(value, 2) for value in (open_, high, low, close)))
    return rows  # type: ignore[return-value]


@settings(max_examples=150, deadline=None)
@given(rows=market(), wishes=st.lists(st.integers(-60, 60), min_size=11, max_size=11), own_price=st.booleans())
def test_the_books_always_balance(rows: list[Row], wishes: list[int], own_price: bool) -> None:
    """Equity is the start plus cash flows of all fills plus the value of what is held."""
    answers = iter(wishes)

    def plan(bars: pd.DataFrame) -> dict[str, Any]:
        close, wish = float(bars["close"].iloc[-1]), next(answers)
        if wish == 0:
            return HOLD
        side = 1 if wish > 0 else -1
        limit = round(close * (1 - side * 0.01), 2) if own_price else None
        return want(wish, stop=close * (1 - side * 0.04), target=close * (1 + side * 0.06), limit=limit)

    costly = config().model_dump()
    costly["backtest"]["default_slippage_bps"] = 5
    costly["backtest"]["transaction_costs"] = {"equities": {}}
    result = run(plan, rows, settings=SystemConfig.model_validate(costly), equity="10000")

    held = result.open_positions[0] if result.open_positions else None
    sign = {"long": 1, "short": -1}
    cash = Decimal(10_000)
    for trade in result.trades:
        cash += sign[trade.side] * trade.quantity * (trade.exit_price - trade.entry_price) - trade.commission
    if held is not None:
        for lot in held.lots:
            cash += held.sign * lot.quantity * (Decimal(str(rows[-1][3])) - lot.price) - lot.commission
        # Each share is covered by exactly one stop-loss.
        assert sum(bracket.quantity for bracket in held.brackets) == abs(held.quantity)
    assert abs(equity(result)[-1] - cash) < Decimal("1e-12")

    bought = sum(
        (order.filled_quantity * (1 if order.action == "BUY" else -1) for s in result.signals for order in s.orders),
        Decimal(0),
    )
    by_bracket = sum(
        (sign[t.side] * t.quantity for t in result.trades if t.exit_reason in ("stop_loss", "take_profit")), Decimal(0)
    )
    assert bought - by_bracket == (held.quantity if held else 0)
    for day, before in zip(result.strategies[1:], result.portfolio, strict=False):
        assert day.cost <= before.equity * Decimal("1.2")


# ── A release over the days it traded ────────────────────────────────────────


def replay(past: TradedPast, rows: Sequence[Row], *signals: dict[str, Any] | None) -> StrategyBacktestResult:
    """Run one strategy on X from the third row on, with 200 dollars of the account's 1000."""
    days = weekdays(len(rows))
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(1000), currencies=["USD"])
    item = TradedStrategy(Scripted("one", script(*signals)), 0.2, "X", release="one_x")
    return tester.run([item], {"X": frame(rows, days)}, us(days), past.start, past=past)


def past_of(terms: dict[int, DayTerms], **values: Any) -> TradedPast:
    days = weekdays(10)
    return TradedPast(days[2], {days[number]: term for number, term in terms.items()}, **values)


TERMS = DayTerms(Decimal(200), Decimal(200), Decimal(1000))


def held_x(*brackets: tuple[int, int, int]) -> HeldPosition:
    lot = HeldLot(Decimal(2), Decimal(80), MONDAY, Decimal(1))
    return HeldPosition("X", 1, MONDAY, [lot], [(Decimal(q), Decimal(s), Decimal(t)) for q, s, t in brackets])


def test_it_begins_with_the_position_and_the_equity_of_the_account() -> None:
    past = past_of({2: TERMS}, positions=[held_x((2, 90, 120))])
    result = replay(past, [FLAT, FLAT, FLAT, (100, 100, 89, 95)])
    assert trades(result) == [("long", Decimal(2), Decimal(80), Decimal(90), "stop_loss")]
    # The gain from 80 to 100 was made before, so 1000 dollars have it already.
    assert equity(result) == [1000, 980]
    assert {record.strategy for record in result.signals} == {"one_x"}


def test_the_capital_and_the_block_of_each_day_count() -> None:
    blocked = replace(TERMS, entry_block="the strategy is paused")
    past = past_of({2: blocked, 3: TERMS, 4: replace(TERMS, capital=Decimal(500))})
    wish = want(5)
    result = replay(past, [FLAT] * 6, wish, wish, wish, want(0))
    assert [(record.outcome, record.reason) for record in result.signals] == [
        ("rejected", "the strategy is paused"),
        ("rejected", "insufficient_capital"),
        ("submitted", None),
        ("skipped", "not run live: live trading has no record of a run"),
    ]
    assert result.open_positions[0].quantity == 5


def test_a_position_opened_at_half_size_stays_so_until_it_is_closed() -> None:
    half, rich = replace(TERMS, size_factor=Decimal("0.5")), replace(TERMS, capital=Decimal(1000))
    past = past_of({2: half, 3: half, 4: rich, 5: rich, 6: rich})
    result = replay(past, [FLAT] * 7, want(1), want(4), want(4), want(0), want(4))
    assert [(record.outcome, record.reason) for record in result.signals] == [
        ("rejected", "half_size_is_less_than_one_share"),
        ("submitted", None),
        ("no_delta", None),  # at full size again, but this position is not filled up
        ("submitted", None),
        ("submitted", None),
    ]
    bought = [(order.action, order.filled_quantity) for record in result.signals for order in record.orders]
    assert bought == [("BUY", 2), ("SELL", 2), ("BUY", 4)]


def test_a_position_of_half_size_from_before_the_first_day_is_known_as_such() -> None:
    held = replace(held_x((2, 50, 200)), smaller=Scaled(Decimal(2), Decimal(4), Decimal("0.5")))
    rich = replace(TERMS, capital=Decimal(1000))
    result = replay(past_of({2: rich, 3: rich}, positions=[held]), [FLAT] * 4, want(4), want(2))
    assert [record.outcome for record in result.signals] == ["no_delta", "submitted"]
    assert [(o.action, o.filled_quantity) for o in result.signals[1].orders] == [("SELL", 1)]


def test_what_the_operator_closed_is_closed() -> None:
    days = weekdays(5)
    close = OutsideClose("X", "SELL", Decimal(1), Decimal(101), "operator")
    past = past_of(
        {2: TERMS},
        positions=[held_x((1, 90, 120), (1, 85, 130))],
        outside_closes={days[2]: [close], days[3]: [close, close]},
    )
    result = replay(past, [FLAT] * 3)
    assert trades(result) == [("long", Decimal(1), Decimal(80), Decimal(101), "operator")]
    assert [(b.quantity, b.stop, b.target) for b in result.open_positions[0].brackets] == [(1, 85, 130)]
    result = replay(past, [FLAT] * 4)
    assert [trade.exit_reason for trade in result.trades] == ["operator", "operator"], "the third has nothing to close"


def test_a_position_that_the_release_does_not_trade_is_an_error() -> None:
    past = past_of({2: TERMS}, positions=[replace(held_x(), symbol="Y")])
    with pytest.raises(StrategyBacktestError, match="began with a position in Y"):
        replay(past, [FLAT] * 4)


# ── Two markets ──────────────────────────────────────────────────────────────


def london_config(*symbols: str, **risk: Any) -> SystemConfig:
    """Like ``config()``, with *symbols* listed in London, in dollars so that no rate is needed."""
    settings = config(**risk).model_dump()
    listing = {"primary_exchange": "LSEETF", "currency": "USD", "market": "LONDON"}
    settings["execution"]["listings"] = dict.fromkeys(symbols, listing)
    return SystemConfig.model_validate(settings)


def calendars(first: date, last: date) -> dict[str, list[date]]:
    return {name: sessions_of(market, first, last) for name, market in MARKETS.items()}


def on_close_of(answers: dict[date, dict[str, Any]]) -> Callable[[pd.DataFrame], dict[str, Any]]:
    """The answer for the morning after the close of a day, and nothing on other mornings."""
    return lambda bars: answers.get(bars.index[-1].date(), HOLD)


class Held(Scripted):
    """Also notes how old it is told that its position is, by the newest bar."""

    def __init__(self, name: str, plan: Callable[[pd.DataFrame], dict[str, Any]]) -> None:
        super().__init__(name, plan)
        self.ages: dict[date, int] = {}

    def generate_signals(self, data: pd.DataFrame) -> Any:
        if self.position is not None:
            self.ages[data.index[-1].date()] = self.position.sessions_held
        return super().generate_signals(data)


def run_markets(
    items: Sequence[TradedStrategy],
    first: date,
    start: date,
    last: date,
    *,
    rows: dict[str, dict[date, Row]] | None = None,
    without: dict[str, date] | None = None,
) -> StrategyBacktestResult:
    """X and Y are US stocks, L and M are listed in London. Bars are flat, except for *rows*."""
    sessions = calendars(first, last)
    bars = {}
    for symbol in [symbol for item in items for symbol in [*item.symbols, *item.extra_symbols]]:
        own = sessions["LONDON" if symbol in "LM" else "US"]
        days = [day for day in own if day != (without or {}).get(symbol)]
        bars[symbol] = frame([(rows or {}).get(symbol, {}).get(day, FLAT) for day in days], days)
    tester = StrategyBacktester(
        london_config("L", "M"), ExchangeRates({}), initial_equity=Decimal(100_000), currencies=["USD"]
    )
    return tester.run(items, bars, sessions, start)


def days_of(result: StrategyBacktestResult, strategy: str) -> list[date]:
    return [record.day for record in result.signals if record.strategy == strategy]


def pair(**plans: Callable[[pd.DataFrame], dict[str, Any]]) -> list[TradedStrategy]:
    """A US strategy on X, listed first, and a London strategy on L."""
    return [
        TradedStrategy(Held("us", plans.get("us", script())), 0.5, "X"),
        TradedStrategy(Held("london", plans.get("london", script())), 0.5, "L"),
    ]


def test_each_strategy_runs_on_the_days_of_its_market() -> None:
    july = run_markets(pair(), date(2026, 6, 29), date(2026, 7, 1), date(2026, 7, 6))
    assert days_of(july, "us") == [date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 6)]
    assert days_of(july, "london") == [date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 3), date(2026, 7, 6)]
    december = run_markets(pair(), date(2026, 12, 22), date(2026, 12, 24), date(2026, 12, 29))
    assert days_of(december, "us") == [date(2026, 12, 24), date(2026, 12, 28), date(2026, 12, 29)]
    assert days_of(december, "london") == [date(2026, 12, 24), date(2026, 12, 29)]
    for result in (july, december):
        assert [day.day for day in result.portfolio] == sorted({record.day for record in result.signals})
        assert result.findings == []
        assert {record.outcome for record in result.signals} == {"no_signal"}


def test_london_takes_its_turn_before_new_york() -> None:
    result = run_markets(pair(), date(2026, 6, 29), date(2026, 7, 1), date(2026, 7, 1))
    assert [record.strategy for record in result.signals] == ["london", "us"]


@pytest.mark.parametrize(
    ("name", "newest", "day"),
    [
        ("london", date(2026, 7, 2), date(2026, 7, 3)),  # New York is closed
        ("us", date(2026, 12, 24), date(2026, 12, 28)),  # London is closed
    ],
)
def test_an_order_fills_on_a_day_on_which_only_its_market_is_open(name: str, newest: date, day: date) -> None:
    items = pair(**{name: on_close_of({newest: want(10)})})
    result = run_markets(items, newest - timedelta(days=3), newest, day)
    (record,) = [record for record in result.signals if record.orders]
    assert (record.day, record.strategy, record.orders[0].fill_price) == (day, name, 100)


def test_the_turn_of_london_leaves_the_stops_of_us_positions_alone() -> None:
    """The US position is sold on the signal at the open. Its stop is below that open, but it is not London's to run."""
    plan = on_close_of({date(2026, 6, 30): want(10), date(2026, 7, 1): want(0)})
    result = run_markets(
        pair(us=plan),
        date(2026, 6, 29),
        date(2026, 7, 1),
        date(2026, 7, 2),
        rows={"X": {date(2026, 7, 2): (85, 86, 84, 85)}},
    )
    assert trades(result) == [("long", 10, 100, 85, "signal")]


def test_on_a_day_without_a_bar_a_position_keeps_its_last_close() -> None:
    result = run_markets(
        pair(us=on_close_of({date(2026, 6, 30): want(10)})),
        date(2026, 6, 29),
        date(2026, 7, 1),
        date(2026, 7, 6),
        rows={"X": {date(2026, 7, 2): (100, 111, 99, 110)}},
    )
    # 1, 2, 3 July (New York closed) and 6 July, when X is back at 100
    assert equity(result) == [100_000, 100_100, 100_100, 100_000]


def test_a_missing_bar_is_judged_by_the_sessions_of_the_market() -> None:
    result = run_markets(pair(), date(2026, 6, 29), date(2026, 7, 2), date(2026, 7, 6), without={"L": date(2026, 7, 2)})
    reasons = {(record.strategy, record.day): record.reason for record in result.signals}
    assert reasons["london", date(2026, 7, 3)] == "no daily bar for 2026-07-02"
    assert reasons["us", date(2026, 7, 6)] is None
    assert [(finding.symbol, finding.day) for finding in result.findings] == [("L", date(2026, 7, 2))]


def test_a_position_is_as_old_as_the_sessions_of_its_market() -> None:
    wish = on_close_of({date(2026, 6, 30): want(10)})
    items = pair(us=wish, london=wish)
    run_markets(items, date(2026, 6, 29), date(2026, 7, 1), date(2026, 7, 6))
    us, london = (item.strategy for item in items)
    assert isinstance(us, Held)
    assert isinstance(london, Held)
    assert us.ages == {date(2026, 7, 1): 1, date(2026, 7, 2): 2}
    assert london.ages == {date(2026, 7, 1): 1, date(2026, 7, 2): 2, date(2026, 7, 3): 3}


@pytest.mark.parametrize(
    ("first", "start", "last", "us", "london"),
    [
        # A holiday in both on 25 May
        (date(2026, 5, 15), date(2026, 5, 18), date(2026, 5, 29), [18, 26], [18, 26]),
        # London only on 31 August, New York only on 7 September
        (date(2026, 8, 21), date(2026, 8, 24), date(2026, 9, 11), [24, 31, 8], [24, 1, 7]),
    ],
)
def test_weekly_is_the_first_session_of_the_week_in_its_market(
    first: date, start: date, last: date, us: list[int], london: list[int]
) -> None:
    items = [replace(item, schedule="weekly") for item in pair()]
    result = run_markets(items, first, start, last)
    assert [day.day for day in days_of(result, "us")] == us
    assert [day.day for day in days_of(result, "london")] == london


def test_each_strategy_trades_as_it_does_on_its_own() -> None:
    first, start, last = date(2026, 8, 21), date(2026, 8, 24), date(2026, 12, 31)
    sessions = calendars(first, last)
    rows = {
        symbol: {
            day: (100 + n % 7, 106 + n % 7, 94 + n % 5, 100 + n % 11)
            for n, day in enumerate(sessions["LONDON" if symbol == "L" else "US"])
        }
        for symbol in "XL"
    }

    def items() -> list[TradedStrategy]:
        def plan(bars: pd.DataFrame) -> dict[str, Any]:
            close = float(bars["close"].iloc[-1])
            return want(10 if int(close) % 3 else 0, stop=close * 0.95, target=close * 1.05)

        return [
            TradedStrategy(Scripted("us", plan), 0.5, "X"),
            TradedStrategy(Scripted("london", plan), 0.5, "L", "weekly"),
        ]

    together = run_markets(items(), first, start, last, rows=rows)
    for alone in items():
        own = run_markets([alone], first, start, last, rows=rows)
        assert own.trades
        assert own.trades == [trade for trade in together.trades if trade.strategy == alone.name]
        assert own.signals == [record for record in together.signals if record.strategy == alone.name]


class Reader(Scripted):
    """Reads the bars of another symbol too."""

    reads = "X"
    extra_symbols = property(lambda self: [self.reads])


def read_by(symbol: str, reads: str, start: date, last: date, **options: Any) -> dict[date, date]:
    """The newest bar of *reads* that a strategy trading *symbol* is shown on each day that it decides."""
    seen: list[date] = []
    strategy = Reader("reader", lambda _bars: HOLD)
    strategy.reads = reads
    strategy.generate_signals = lambda _bars: seen.append(strategy.other_bars[reads].index[-1].date()) or HOLD  # type: ignore[method-assign, func-returns-value]
    result = run_markets([TradedStrategy(strategy, 1.0, symbol, **options)], date(2026, 8, 3), start, last)
    asked = [record.day for record in result.signals if record.outcome != "missed"]
    return dict(zip(asked, seen, strict=True))


def test_each_strategy_reads_the_last_session_that_had_closed_in_the_other_market() -> None:
    """31 August is a holiday in London only, 7 September in New York only."""
    week = date(2026, 8, 28), date(2026, 9, 9)
    aug, sep = functools.partial(date, 2026, 8), functools.partial(date, 2026, 9)
    assert read_by("L", "X", *week) == {
        aug(28): aug(27),
        sep(1): aug(31),  # which London did not trade
        sep(2): sep(1),
        sep(3): sep(2),
        sep(4): sep(3),
        sep(7): sep(4),
        sep(8): sep(4),  # New York was closed on the 7th
        sep(9): sep(8),
    }
    # London has opened when New York decides, so its bar of that day is not finished.
    assert read_by("X", "L", *week) == {
        aug(28): aug(27),
        aug(31): aug(28),
        sep(1): aug(28),
        sep(2): sep(1),
        sep(3): sep(2),
        sep(4): sep(3),
        sep(8): sep(7),
        sep(9): sep(8),
    }


@pytest.mark.parametrize(
    ("without", "reasons"),
    [
        # Thursday the 3rd: the strategy misses it on Friday.
        (date(2026, 9, 3), {date(2026, 9, 4): "no daily bar of X for 2026-09-03"}),
        # The last session before Labor Day is the newest one on two mornings.
        (
            date(2026, 9, 4),
            {
                date(2026, 9, 7): "no daily bar of X for 2026-09-04",
                date(2026, 9, 8): "no daily bar of X for 2026-09-04",
            },
        ),
        # A holiday in London: the bar of Friday is not the newest one on Tuesday, but new to the strategy.
        (date(2026, 8, 28), {date(2026, 9, 1): "daily bars to check: X has no bar of 2026-08-28"}),
    ],
)
def test_a_missing_bar_of_the_other_market_skips_the_day(without: date, reasons: dict[date, str]) -> None:
    item = TradedStrategy(Reader("reader", script()), 1.0, "L")
    start, last = date(2026, 8, 27), date(2026, 9, 9)
    result = run_markets([item], date(2026, 8, 3), start, last, without={"X": without})
    assert {record.day: record.reason for record in result.signals if record.outcome == "missed"} == reasons


def test_the_other_market_adds_no_days_to_the_run() -> None:
    result = run_markets(
        [TradedStrategy(Reader("reader", script()), 1.0, "L")], date(2026, 8, 3), date(2026, 8, 28), date(2026, 9, 2)
    )
    assert [day.day for day in result.portfolio] == [date(2026, 8, 28), date(2026, 9, 1), date(2026, 9, 2)]


def test_a_strategy_that_trades_in_two_markets_is_refused() -> None:
    item = TradedStrategy(TwoBasket({}), 1.0)
    tester = StrategyBacktester(london_config("L", "Y"), ExchangeRates({}), initial_equity=Decimal(1000))
    bars = {symbol: frame([FLAT, FLAT]) for symbol in "XLY"}
    with pytest.raises(StrategyBacktestError, match="trades symbols from London and New York"):
        tester.run([item], bars, calendars(MONDAY, date(2026, 1, 9)), MONDAY)


# ── Entries that wait for a level ────────────────────────────────────────────

TRIGGER: Row = (101, 106, 100, 104)
"""Opens below a level of 105 and reaches it."""


@pytest.mark.parametrize(
    ("day", "price"),
    [
        (TRIGGER, "105"),
        ((106, 108, 105.5, 107), "106"),
        ((109, 110, 107, 108), "107.10"),
        ((109, 110, 108, 109), None),
        ((101, 104.99, 100, 103), None),
    ],
    ids=["triggers", "opens-beyond-the-level", "comes-back-to-the-limit", "stays-beyond", "never-reaches"],
)
def test_the_fill_of_a_stop_entry(day: Row, price: str | None) -> None:
    result = run(script(want(10, level=105)), [FLAT, day])
    order = result.signals[0].orders[0]
    assert (order.order_type, order.good_for, order.entry_stop, order.limit_price) == (
        "STP LMT",
        "DAY",
        Decimal(105),
        Decimal("107.10"),
    )
    assert (order.filled_quantity, order.fill_price) == ((10, Decimal(price)) if price else (0, None))
    assert [p.quantity for p in result.open_positions] == ([10] if price else [])


def test_a_stop_entry_that_did_not_fill_is_gone_the_next_day() -> None:
    result = run(script(want(10, level=105)), [FLAT, (109, 110, 108, 109), TRIGGER])
    assert result.open_positions == []
    assert [len(record.orders) for record in result.signals] == [1, 0]


@pytest.mark.parametrize(
    ("day", "price"),
    [
        ((99, 100, 94, 96), "95"),
        ((94, 94.5, 92, 93.5), "94"),
        ((92, 93.5, 91, 92), "93.10"),
        ((92, 93, 91, 92), None),
        ((99, 100, 95.01, 96), None),
    ],
    ids=["triggers", "opens-beyond-the-level", "comes-back-to-the-limit", "stays-beyond", "never-reaches"],
)
def test_the_fill_of_a_stop_entry_of_a_short_sale(day: Row, price: str | None) -> None:
    result = run(script(want(-10, stop=110, target=80, level=95)), [FLAT, day])
    order = result.signals[0].orders[0]
    assert (order.action, order.entry_stop, order.limit_price) == ("SELL", Decimal(95), Decimal("93.10"))
    assert order.fill_price == (Decimal(price) if price else None)
    assert [p.quantity for p in result.open_positions] == ([-10] if price else [])


@pytest.mark.parametrize(
    ("day", "exit_price", "reason"),
    [
        ((101, 106, 89, 95), 90, "stop_loss"),
        ((101, 106, 89, 104), 90, "stop_loss"),  # the low may have come first: the worse case counts
        ((101, 121, 100, 118), 120, "take_profit"),
        ((106, 121, 105, 110), 120, "take_profit"),  # filled at the open, so the whole day came after
        ((109, 121, 107, 120.5), 120, "take_profit"),
        ((109, 121, 107, 110), None, None),  # came back to the limit: only the close is known to be later
    ],
)
def test_stop_and_target_on_the_day_of_a_stop_entry(day: Row, exit_price: int | None, reason: str | None) -> None:
    result = run(script(want(10, level=105)), [FLAT, day])
    assert result.signals[0].orders[0].filled_quantity == 10
    assert [(t.exit_price, t.exit_reason) for t in result.trades] == ([(exit_price, reason)] if reason else [])


OFF = {"entry_stop_limit_pct": None}


@pytest.mark.parametrize(("day", "price"), [(TRIGGER, 105), ((150, 151, 149, 150), 150), ((101, 104, 100, 103), None)])
def test_without_the_limit_setting_a_stop_entry_pays_any_open(day: Row, price: int | None) -> None:
    result = run(script(want(10, target=200, level=105)), [FLAT, day], settings=config(**OFF))
    order = result.signals[0].orders[0]
    assert (order.order_type, order.good_for, order.entry_stop, order.limit_price) == ("STP", "DAY", 105, None)
    assert order.fill_price == price


@pytest.mark.parametrize(
    ("risk", "limit", "refused"),
    [
        ({}, 107.10, None),
        ({}, 107.11, "price_cap_exceeded"),
        (OFF, 115.0, None),
    ],
)
def test_the_own_limit_of_a_stop_entry(risk: dict[str, Any], limit: float, refused: str | None) -> None:
    result = run(script(want(10, limit=limit, level=105)), [FLAT, FLAT], settings=config(**risk))
    record = result.signals[0]
    order = record.orders[0]
    assert (record.reason, order.refused) == (refused, refused)
    assert (order.order_type, order.limit_price) == ("STP LMT", Decimal(str(limit)))


def test_a_level_far_from_the_last_close_is_no_reason_to_refuse() -> None:
    result = run(script(want(10, stop=150, target=250, level=200)), [FLAT, FLAT])
    assert (result.signals[0].outcome, result.signals[0].reason) == ("submitted", None)


@pytest.mark.parametrize(
    ("risk", "stop", "target", "refused"),
    [
        ({}, 104.99, 107.11, None),  # the stop-loss may be above the last close
        ({}, 105, 120, "invalid_bracket_prices"),
        ({}, 90, 107.10, "invalid_bracket_prices"),
        (OFF, 104.99, 105.01, None),  # without a limit the level takes its place
        (OFF, 90, 105, "invalid_bracket_prices"),
        (OFF, 105, 120, "invalid_bracket_prices"),
    ],
)
def test_brackets_have_to_fit_the_level_and_the_limit(
    risk: dict[str, Any], stop: float, target: float, refused: str | None
) -> None:
    plan = script(want(10, stop=stop, target=target, level=105))
    result = run(plan, [FLAT, FLAT], settings=config(**risk))
    assert result.signals[0].orders[0].refused == refused


@pytest.mark.parametrize(
    ("position", "level", "limit", "risk", "wanted"),
    [
        (1, None, None, {}, 100),  # without a level: the last close
        (1, 105, None, {}, 93),  # 10,000 dollars at the limit of 107.10
        (1, 105, 106.0, {}, 94),
        (1, 105, None, OFF, 90),  # no limit: the level and 5% on top
        (-1, 95, None, {}, -105),  # a short sale brings at most its level
    ],
)
def test_a_share_of_the_capital_is_sized_at_the_most_it_can_cost(
    position: int, level: float | None, limit: float | None, risk: dict[str, Any], wanted: int
) -> None:
    stop, target = (90, 120) if position > 0 else (110, 80)
    signal = want(position, stop=stop, target=target, limit=limit, level=level) | {"capital_share": 0.1}
    result = run(script(signal), [FLAT, FLAT], settings=config(**risk))
    assert (result.signals[0].wanted, result.signals[0].reason) == (wanted, None)


@pytest.mark.parametrize(("level", "size"), [(None, 7), (105, 6)])
def test_the_largest_order_counts_the_limit_of_a_stop_entry(level: float | None, size: int) -> None:
    result = run(script(want(10, level=level)), [FLAT, FLAT], settings=config(per_strategy_max_notional=700.0))
    assert result.signals[0].orders[0].quantity == size


@pytest.mark.parametrize(("equity_of_account", "reason"), [("1071", None), ("1070", "insufficient_capital")])
def test_the_capital_of_a_strategy_counts_the_limit(equity_of_account: str, reason: str | None) -> None:
    """10 shares at a limit of 107.10. At the last close of 100 both would be enough."""
    days = weekdays(2)
    tester = StrategyBacktester(
        config(concentration_limit_pct=100.0),
        ExchangeRates({}),
        initial_equity=Decimal(10) * Decimal(equity_of_account),
        currencies=["USD"],
    )
    item = TradedStrategy(Scripted("one", script(want(10, level=105))), 0.1, "X")
    result = tester.run([item], {"X": frame([FLAT, FLAT])}, us(days), days[1])
    assert result.signals[0].reason == reason


@pytest.mark.parametrize(("pct", "second"), [(31.42, None), (31.41, "concentration_limit, already used by first")])
def test_a_waiting_stop_entry_counts_with_its_limit_for_the_concentration(pct: float, second: str | None) -> None:
    """20 shares at 107.10 and 10 at 100 are 3,142 dollars of 10,000."""
    reasons = two(want(20, level=105), want(10), (0.5, 0.5), concentration_limit_pct=pct)
    assert reasons == [None, second]


@pytest.mark.parametrize(("pct", "second"), [(20.71, None), (20.70, "currency_exposure_limit, already used by first")])
def test_a_waiting_stop_entry_counts_with_its_limit_for_the_currency(pct: float, second: str | None) -> None:
    """20 shares at 107.10 and 20 at 100 dollars are 2,071 pounds of 10,000."""
    days = weekdays(2)
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(days, Decimal(2))})
    tester = StrategyBacktester(
        config(max_currency_exposure_pct=pct), rates, initial_equity=Decimal(10_000), currencies=["GBP"]
    )
    items = [
        TradedStrategy(Scripted("first", script(want(20, level=105))), 0.5, "X"),
        TradedStrategy(Scripted("second", script(want(20))), 0.5, "Y"),
    ]
    result = tester.run(items, {symbol: frame([FLAT, FLAT]) for symbol in "XY"}, us(days), days[1])
    assert [record.reason for record in result.signals] == [None, second]


# ── Weekly entries that wait ─────────────────────────────────────────────────


def weekly(
    rows: Sequence[Row], plan: Callable[[pd.DataFrame], dict[str, Any]] | None = None
) -> tuple[StrategyBacktestResult, Scripted]:
    """A weekly strategy from Monday 12 January on, which always wants to buy above 105."""
    days = weekdays(len(rows))
    strategy = Scripted("one", plan or (lambda _bars: want(10, level=105)))
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(100_000), currencies=["USD"])
    item = TradedStrategy(strategy, 1.0, "X", schedule="weekly")
    return tester.run([item], {"X": frame(rows, days)}, us(days), days[5]), strategy


def test_a_weekly_entry_is_sent_again_until_the_next_run() -> None:
    result, strategy = weekly([FLAT] * 11)
    days = weekdays(11)
    assert [record.day for record in result.signals] == days[5:]
    assert [record.orders[0].order_type for record in result.signals] == ["STP LMT"] * 6
    friday, next_friday = (pd.Timestamp(days[number], tz="UTC") for number in (4, 9))
    assert [bars.index[-1] for bars in strategy.seen] == [friday] * 5 + [next_friday]
    assert all(bars.equals(strategy.seen[0]) for bars in strategy.seen[:5])
    assert result.open_positions == []


def test_a_weekly_entry_that_fills_later_in_the_week_is_not_sent_again() -> None:
    result, _ = weekly([FLAT] * 7 + [TRIGGER, FLAT, FLAT, FLAT])
    days = weekdays(11)
    assert [record.day for record in result.signals] == [*days[5:8], days[10]]
    assert result.signals[2].orders[0].fill_price == 105
    assert result.signals[3].outcome == "no_delta"


def test_a_weekly_entry_that_was_stopped_out_is_not_sent_again_in_that_week() -> None:
    result, _ = weekly([FLAT] * 6 + [(101, 106, 89, 95), FLAT, FLAT, FLAT, FLAT])
    days = weekdays(11)
    assert [(t.exit_day, t.exit_reason) for t in result.trades] == [(days[6], "stop_loss")]
    assert [record.day for record in result.signals] == [days[5], days[6], days[10]]
    assert result.signals[2].orders[0].order_type == "STP LMT"  # the next run decides anew


def test_a_weekly_signal_without_a_level_is_not_sent_again() -> None:
    result, _ = weekly([FLAT] * 11, lambda _bars: want(10, limit=98))
    days = weekdays(11)
    assert [record.day for record in result.signals] == [days[5], days[10]]


def test_a_jump_on_monday_stops_the_repeat_on_tuesday() -> None:
    result, _ = weekly([FLAT] * 5 + [(70, 70, 60, 61)] + [(61, 62, 60, 61)])
    monday, tuesday = result.signals
    assert monday.outcome == "submitted"
    assert (tuesday.day, tuesday.outcome, tuesday.orders) == (weekdays(7)[6], "missed", [])
    assert tuesday.reason == (
        f"daily bars to check: X moved by -40% on {weekdays(6)[5]}, and more than 25% may be wrong data"
    )


@pytest.mark.parametrize("jump", [False, True])
def test_a_weekly_entry_that_is_sent_again_reads_the_other_symbol_as_it_was(*, jump: bool) -> None:
    days = weekdays(8)
    others = [(n, n, n, n) for n in range(100, 108)]
    if jump:
        others[5:] = [(50, 50, 50, 50)] * 3
    strategy = Ruled(lambda _bars: want(1, level=105), lambda _held: None, ["M"])
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(10_000), currencies=["USD"])
    item = TradedStrategy(strategy, 1.0, "X", schedule="weekly")
    result = tester.run([item], {"X": frame([FLAT] * 8, days), "M": frame(others, days)}, us(days), days[5])
    sent = ["submitted", "missed", "submitted"] if jump else ["submitted"] * 3
    outcomes = [record.outcome for record in result.signals]
    assert [bars.index[-1].date() for bars in strategy.others] == [days[4]] * outcomes.count("submitted")
    assert outcomes == (["submitted", "missed", "missed"] if jump else sent)


def test_the_order_of_the_list_also_counts_for_an_entry_that_is_sent_again() -> None:
    """Each may cost 6,426 dollars in X, and the limit for both is 12,000."""
    days = weekdays(7)
    items = [
        TradedStrategy(Scripted("slow", lambda _bars: want(60, level=105)), 0.5, "X", schedule="weekly"),
        TradedStrategy(Scripted("quick", lambda _bars: want(60, level=105)), 0.5, "X"),
    ]
    tester = StrategyBacktester(
        config(concentration_limit_pct=60.0), ExchangeRates({}), initial_equity=Decimal(20_000), currencies=["USD"]
    )
    result = tester.run(items, {"X": frame([FLAT] * 7, days)}, us(days), days[5])
    assert [(record.strategy, record.outcome) for record in result.signals] == [
        ("slow", "submitted"),
        ("quick", "rejected"),
    ] * 2


# ── Universe strategies with entries that wait ───────────────────────────────


@pytest.mark.parametrize(
    ("day", "price"),
    [(TRIGGER, 105), ((106, 108, 105.5, 107), 106), ((101, 104, 100, 103), None)],
    ids=["triggers", "opens-beyond-the-level", "never-reaches"],
)
def test_a_basket_buys_at_its_level_and_sizes_at_the_limit(day: Row, price: int | None) -> None:
    basket = Basket({"X": 0.5}, stops={"X": 105.0})
    result = run_basket(basket, {"X": [FLAT, day], "Y": [FLAT] * 2, "Z": [FLAT] * 2})
    order = result.signals[0].orders[0]
    assert (order.order_type, order.good_for, order.entry_stop, order.limit_price) == (
        "STP LMT",
        "DAY",
        Decimal(105),
        Decimal("107.10"),
    )
    assert order.quantity == 46  # 5,000 dollars at 107.10, not at 100
    assert (order.filled_quantity, order.fill_price) == ((46, price) if price else (0, None))


def test_a_stop_buy_after_sells_waits_for_its_level() -> None:
    basket = Basket({"X": 1.0}, {"Y": 1.0}, stops={"Y": 105.0})
    rows = {"X": [FLAT, FLAT, (90, 91, 89, 90)], "Y": [FLAT, FLAT, TRIGGER], "Z": [FLAT] * 3}
    result = run_basket(basket, rows)
    buy = next(s.orders[0] for s in result.signals if s.symbol == "Y" and s.orders)
    # X sold at 90 leaves 9,000 dollars, and a share of Y may cost 107.10
    assert (buy.quantity, buy.good_for, buy.fill_price) == (84, "DAY", 105)
    assert held(result) == {"Y": 84}


def test_the_atr_brackets_of_a_stop_buy_are_measured_from_the_level() -> None:
    settings = config().model_dump()
    settings["execution"]["universe_bracket_overrides"] = {"basket": {"bracket_policy": "atr_bracket", "atr_period": 2}}
    quiet: Row = (100, 101, 99, 100)  # an average range of 2, so the stop is 4 below and the target 6 above
    basket = Basket({"X": 0.1}, stops={"X": 105.0})
    rows = {"X": [quiet] * 3 + [TRIGGER], "Y": [quiet] * 4, "Z": [quiet] * 4}
    days = weekdays(4)
    tester = StrategyBacktester(
        SystemConfig.model_validate(settings), ExchangeRates({}), initial_equity=Decimal(10_000), currencies=["USD"]
    )
    bars = {symbol: frame(prices, days) for symbol, prices in rows.items()}
    result = tester.run([TradedStrategy(basket, 1.0)], bars, us(days), days[3])
    order = result.signals[0].orders[0]
    assert (order.refused, order.brackets) == (None, (Decimal(101), Decimal(111)))
    assert order.fill_price == 105


# ── A replay with entries that waited ────────────────────────────────────────


@pytest.mark.parametrize(
    ("waited", "sent"),
    [({5: False}, True), ({5: True}, False), ({}, False), ({4: False}, False), ({5: False, 6: True}, False)],
    ids=["waits", "had-filled", "none-sent", "from-last-week", "filled-on-tuesday"],
)
def test_a_replay_that_starts_mid_week_sends_a_waiting_entry_again(waited: dict[int, bool], sent: bool) -> None:
    days = weekdays(10)
    start = days[7]  # Wednesday
    past = TradedPast(
        start,
        dict.fromkeys(days[7:], TERMS),
        stop_entries={days[n]: filled for n, filled in waited.items()},
    )
    tester = StrategyBacktester(config(), ExchangeRates({}), initial_equity=Decimal(1000), currencies=["USD"])
    strategy = Scripted("one", lambda _bars: want(1, level=105))
    item = TradedStrategy(strategy, 0.2, "X", schedule="weekly", release="one_x")
    result = tester.run([item], {"X": frame([FLAT] * 10, days)}, us(days), start, past=past)
    assert [record.day for record in result.signals] == (days[7:] if sent else [])
    if sent:
        assert strategy.seen[0].index[-1] == pd.Timestamp(days[4], tz="UTC")
