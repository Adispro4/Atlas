"""The strategy backtest and ``live.py`` make the same trades from the same prices.

The same strategies run through the real live process with the simulated broker,
and through the backtest. Signals, fills, positions and equity must be equal on
every day. The broker walks each daily bar from the open to the worse extreme,
the better one and the close. For an entry that still waits after the open, the
better extreme comes first, because the backtest does not count it.
"""

from __future__ import annotations

import asyncio
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from src.backtest.strategy_backtest import StrategyBacktester, TradedStrategy
from src.core.config import load_and_validate_config
from src.core.currency import ExchangeRates
from src.core.traded_past import read_traded_past
from src.execution.orders import position_changes
from src.strategy.base import BaseStrategy
from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.decision import LESS_THAN_ONE_SHARE
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.backtest.strategy_backtest import StrategyBacktestResult
    from src.core.traded_past import TradedPast
    from src.strategy.models import PositionView
    from tests.e2e.harness import Atlas, Harness

START = date(2026, 8, 17)
LABOR_DAY = date(2026, 9, 7)
HISTORY = 20
"""Sessions before the first trading day."""

Bar = tuple[date, float, float, float, float, float]
Fill = tuple[date, str, str, float]


@dataclass
class Market:
    """Prices of each symbol, and what each strategy wants on the close of each day."""

    days: list[date]
    bars: dict[str, list[Bar]]
    wishes: dict[str, dict[date, dict[str, Any]]]

    def plan(self, name: str) -> Callable[[Any], dict[str, Any]]:
        """The strategy. It knows nothing but its bars."""

        def answer(data: Any) -> dict[str, Any]:
            newest = next(iter(data.values())) if isinstance(data, dict) else data
            return self.wishes[name][newest.index[-1].date()]

        return answer

    def closing_rule(self, log: list[Any]) -> Callable[[Any, PositionView], str | None]:
        """Closes what has gained 2% or is four sessions old. Notes in *log* what it was told."""

        def reason(data: Any, position: PositionView) -> str | None:
            log.append((data.index[-1].date(), position.side, position.quantity, position.sessions_held))
            log.append(round(position.avg_entry_price, 6))
            gain = float(data["close"].iloc[-1]) / position.avg_entry_price - 1
            if (gain if position.side == "long" else -gain) > 0.02:
                return "gained 2%"
            return "four sessions" if position.sessions_held >= 4 else None

        return reason


@dataclass
class Records:
    """What happened, in a form that both sides can fill in."""

    signals: list[tuple[date, str, str, str | None, float]] = field(default_factory=list)
    fills: dict[Fill, float] = field(default_factory=lambda: defaultdict(float))
    """Shares by day, symbol, side and price."""
    positions: dict[tuple[date, str], float] = field(default_factory=dict)
    equity: dict[date, float] = field(default_factory=dict)
    told: list[Any] = field(default_factory=list)
    """What the closing rule was told about its position."""
    exits: list[tuple[str, str, float, str]] = field(default_factory=list)
    """Strategy, symbol, shares and reason of each closing fill."""


STRATEGIES = {
    "trend": ("AAPL", "daily", 0.25),
    "swing": ("KO", "daily", 0.15),
    "slow": ("PEP", "weekly", 0.15),
    "second": ("KO", "daily", 0.15),
    "ruled": ("JNJ", "daily", 0.05),
}
"""Symbol, schedule and weight. ``ruled`` sizes by its capital and has a closing rule."""

UNIVERSES = {
    "rotate": (["JPM", "MCD", "PG", "WMT"], "daily", 0.15),
    "guarded": (["HD", "MCD", "NKE"], "weekly", 0.1),
}
"""Symbols, schedule and weight. ``guarded`` has a stop-loss and target for each entry."""

SHARED = {"KO", "MCD"}
ALONE = {"trend", "slow", "ruled"}
"""The strategies that share no symbol."""
JUMP = ("PG", HISTORY + 12)
GAP = ("NKE", HISTORY + 22)
"""Symbol and session of the bars that a strategy must not act on."""

SYMBOLS = sorted(
    {symbol for symbol, _, _ in STRATEGIES.values()} | {s for names, _, _ in UNIVERSES.values() for s in names}
)


def _sessions(count: int) -> list[date]:
    days = [START + timedelta(days=n) for n in range(count * 2)]
    return [day for day in days if day.weekday() < 5 and day != LABOR_DAY][:count]


def _market(seed: int, count: int, *, levels: bool = True) -> Market:
    """Random prices and wishes. Bars are too narrow to reach the stop and the target of one entry.

    One symbol has a session without a bar, and another moves by a third in a day.
    """
    dice = random.Random(seed)  # noqa: S311 — not a secret
    days = _sessions(HISTORY + count)
    bars: dict[str, list[Bar]] = {}
    wishes: dict[str, dict[date, dict[str, Any]]] = {}
    for symbol in SYMBOLS:
        close = dice.uniform(60, 140)
        rows: list[Bar] = []
        for number, day in enumerate(days):
            if (symbol, number) == JUMP:
                close *= 1.4
            open_ = close * dice.choice([1.0, dice.uniform(0.985, 1.015), dice.uniform(0.95, 1.05)])
            close = open_ * dice.uniform(0.97, 1.03)
            high = max(open_, close) * dice.uniform(1.0, 1.02)
            low = min(open_, close) * dice.uniform(0.98, 1.0)
            rows.append((day, *(round(price, 2) for price in (open_, high, low, close)), 1e6))  # type: ignore[arg-type]
            close = rows[-1][4]
        bars[symbol] = rows
    for name, (symbol, _schedule, _weight) in STRATEGIES.items():
        wishes[name] = {row[0]: _wish(dice, row[4], by_capital=name == "ruled") for row in bars[symbol]}
    for name, (symbols, _schedule, _weight) in UNIVERSES.items():
        wishes[name] = {}
        for number, day in enumerate(days):
            if number and dice.random() < 0.3:
                wishes[name][day] = wishes[name][days[number - 1]] | {"limit_prices": {}}
            else:
                wishes[name][day] = _portfolio(dice, {symbol: bars[symbol][number][4] for symbol in symbols})
    if levels:
        _add_levels(random.Random(seed + 1), bars, wishes)  # noqa: S311
    return Market(days, bars, wishes)


def _add_levels(dice: random.Random, bars: dict[str, list[Bar]], wishes: dict[str, dict[date, dict[str, Any]]]) -> None:
    """Let some entries wait for a level, of strategies and symbols that no two strategies share."""
    for name in ALONE:
        for wish in wishes[name].values():
            if wish["signal"] and wish["target_position_size"] and dice.random() < (1.0 if name == "slow" else 0.5):
                side, prices = wish["signal"], wish["metadata"]
                middle = (prices["stop_loss_price"] * 0.65) + (prices["take_profit_price"] * 0.35)
                level = round(middle * (1 + side * dice.uniform(0.0, 0.02)), 2)
                own = round(level * (1 + side * dice.uniform(0.0, 0.025)), 2) if dice.random() < 0.4 else None
                prices |= {"entry_stop_price": level}
                prices.pop("limit_price", None)
                if own is not None:
                    prices["limit_price"] = own
    closes_of = {symbol: {row[0]: row[4] for row in rows} for symbol, rows in bars.items()}
    for of_day in (wishes[name] for name in UNIVERSES):
        for day, target in of_day.items():
            levels = {
                symbol: round(closes_of[symbol][day] * dice.uniform(1.0, 1.02), 2)
                for symbol in target["positions"]
                if symbol not in SHARED and dice.random() < 0.4
            }
            limits = {symbol: price for symbol, price in target["limit_prices"].items() if symbol not in levels}
            of_day[day] = target | {"entry_stop_prices": levels, "limit_prices": limits}


def _without_gap(symbol: str, rows: list[Bar]) -> list[Bar]:
    return [row for number, row in enumerate(rows) if (symbol, number) != GAP]


def _portfolio(dice: random.Random, closes: dict[str, float]) -> dict[str, Any]:
    chosen = dice.sample(sorted(closes), dice.randint(0, len(closes)))
    shares = [dice.uniform(0.1, 1.0) for _ in chosen]
    total = sum(shares) / dice.choice([1.0, 0.98, 0.7])
    return {
        "positions": {symbol: share / total for symbol, share in zip(chosen, shares, strict=True)},
        "confidence": 0.9,
        "metadata": {},
        "limit_prices": {s: round(closes[s] * dice.uniform(0.98, 1.02), 2) for s in chosen if dice.random() < 0.25},
    }


def _wish(dice: random.Random, close: float, *, by_capital: bool = False) -> dict[str, Any]:
    kind = dice.random()
    if kind < 0.35:
        return {**signal(1, stop=1, goal=1), "signal": 0}
    target = 0 if kind < 0.45 else dice.choice([20, 20, 35, 60, 160, 400, -15, -40])
    side = -1 if target < 0 else 1
    price = round(close * (1 - side * dice.uniform(-0.025, 0.02)), 2) if dice.random() < 0.4 else None
    stop = round(close * (1 - side * dice.uniform(0.03, 0.05)), 2)
    goal = round(close * (1 + side * dice.uniform(0.04, 0.07)), 2)
    wish = signal(target, stop=stop, goal=goal, price=price)
    return wish | {"capital_share": dice.choice([1.0, 0.5, 0.02])} if by_capital else wish


# ── Live ─────────────────────────────────────────────────────────────────────


def _trade_live(harness: Harness, market: Market) -> Records:
    records = Records()
    broker = harness.broker
    broker.holidays.add(LABOR_DAY)
    for name, (symbol, schedule, weight) in STRATEGIES.items():
        closes = market.closing_rule(records.told) if name == "ruled" else None
        harness.add_strategy(name, market.plan(name), symbol=symbol, schedule=schedule, weight=weight, closes=closes)
    for name, (symbols, schedule, weight) in UNIVERSES.items():
        harness.add_universe_strategy(name, symbols, market.plan(name), frequency=schedule, weight=weight)
    trading_days = market.days[HISTORY:]

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        for number, day in enumerate(trading_days, start=HISTORY):
            today = {symbol: rows[number] for symbol, rows in market.bars.items() if (symbol, number) != GAP}
            for symbol, rows in market.bars.items():
                broker.bars[symbol] = _without_gap(symbol, rows[:number])
                broker.prices[symbol] = broker.bars[symbol][-1][4]
            await _refresh_equity(atlas)
            harness.set_time(f"{day}T09:00:00")
            new_week = market.days[number - 1].isocalendar()[1] != day.isocalendar()[1]
            due = {
                name for name, (_, schedule, _) in (STRATEGIES | UNIVERSES).items() if schedule == "daily" or new_week
            }
            await atlas.until(lambda day=day, due=due: _answered(harness, day) >= due, f"the run of {day}")
            await _quiet(harness, atlas, before_open=True)
            harness.set_time(f"{day}T09:30:01")
            broker.open_market(**{symbol: bar[1] for symbol, bar in today.items()})
            await _quiet(harness, atlas)
            for symbol, bar in today.items():
                await _walk(harness, atlas, symbol, bar)
            harness.set_time(f"{day}T16:00:01")
            broker.close_market()
            broker.send_marks()
            await _quiet(harness, atlas)
            for symbol in market.bars:
                records.positions[day, symbol] = broker.position(symbol)
            records.equity[day] = await atlas.equity()
            for symbol in SYMBOLS:
                if symbol not in SHARED:  # strategies that share a symbol may be on opposite sides
                    low, high = broker.worst_case_positions(symbol)
                    held = broker.position(symbol)
                    assert low >= min(held, 0) and high <= max(held, 0), f"{symbol} on {day}: orders left behind"
        await atlas.stop()

    harness.set_time(f"{trading_days[0]}T08:30:00")
    assert harness.run(script, timeout=240) == 0

    names = "recorded_at, strategy_name, outcome, reason, COALESCE(target_quantity, 0)"
    for at, *rest in harness.rows("audit", f"SELECT {names} FROM strategy_signals ORDER BY id"):  # noqa: S608
        records.signals.append((datetime.fromisoformat(at).date(), *rest))  # type: ignore[arg-type]
    for fill in broker.fills:
        side = "BUY" if fill.order.sign > 0 else "SELL"
        records.fills[fill.when.date(), fill.order.symbol, side, fill.price] += fill.shares
    query = "SELECT strategy_name, symbol, quantity, exit_reason FROM strategy_trades WHERE exit_reason IS NOT NULL"
    records.exits = harness.rows("live_state", query)  # type: ignore[assignment]
    return records


def _answered(harness: Harness, day: date) -> set[str]:
    query = "SELECT DISTINCT strategy_name FROM strategy_signals WHERE recorded_at >= ?"
    return {name for (name,) in harness.rows("audit", query, day.isoformat())}


async def _refresh_equity(atlas: Atlas) -> None:
    """Atlas does this every 10 seconds, but a whole day takes less here."""
    assert atlas.shutdown_manager is not None
    equity = await atlas.shutdown_manager._equity_provider.get_equity()
    atlas.shutdown_manager._capital_allocator.update_account_equity(equity)


async def _walk(harness: Harness, atlas: Atlas, symbol: str, bar: Bar) -> None:
    """Move the price through the bar, stopping at the price of every order on the way."""
    _day, _open, high, low, close, _volume = bar
    held = harness.broker.position(symbol)
    waiting = [o for o in harness.broker.working_orders(symbol) if not o.order.parentId and not o.order.ocaGroup]
    long_side = waiting[0].sign > 0 if waiting else held > 0
    extremes = [low, high] if long_side else [high, low]
    if waiting:
        extremes.reverse()
    touched = {o.order.lmtPrice for o in waiting if o.order.orderType == "STP LMT"}
    if (low in touched and long_side) or (high in touched and not long_side):
        # The day only touches the limit of an entry that opened beyond it. The backtest does not count that.
        extremes[-1] = round(extremes[-1] + (0.01 if long_side else -0.01), 2)
    for end in [*extremes, close]:
        while (now := harness.broker.prices[symbol]) != end:
            levels = {
                float(price)
                for order in harness.broker.working_orders(symbol)
                for kind, price in (("LMT", order.order.lmtPrice), ("STP", order.order.auxPrice))
                if kind in order.order.orderType
            }
            between = [level for level in levels if min(now, end) < level < max(now, end)]
            fills = len(harness.broker.fills)
            harness.broker.trade(symbol, (min(between) if end > now else max(between)) if between else end)
            if len(harness.broker.fills) != fills:
                await _quiet(harness, atlas)


async def _quiet(harness: Harness, atlas: Atlas, *, before_open: bool = False) -> None:
    """Wait until Atlas has nothing left to do and its books agree with the broker.

    Before the open, exits wait for the auction.
    """
    manager, broker = atlas.execution_manager, harness.broker
    assert manager is not None

    def settled() -> bool:
        books: dict[str, float] = defaultdict(float)
        for name, (symbol, _schedule, _weight) in STRATEGIES.items():
            books[symbol] += atlas.held(name, symbol)
        for name, (symbols, _schedule, _weight) in UNIVERSES.items():
            for symbol in symbols:
                books[symbol] += atlas.held(name, symbol)
        exits = manager._changer._exits and not before_open
        return not exits and all(broker.position(symbol) == held for symbol, held in books.items())

    same = 0
    before: tuple[int, ...] = ()
    while same < 4:
        await atlas.until(settled, f"the books to agree: {broker.positions}")
        working = len([order for order in broker.orders.values() if order.working])
        rows = harness.rows("audit", "SELECT COUNT(*) FROM strategy_signals")[0][0]
        now = len(broker.calls), len(broker.fills), working, rows
        same, before = (same + 1 if now == before else 0), now
        await asyncio.sleep(0.02)


# ── Backtest ─────────────────────────────────────────────────────────────────


class _Same(BaseStrategy):
    """The strategy of the live run."""

    def __init__(
        self,
        name: str,
        plan: Callable[[Any], dict[str, Any]],
        closes: Callable[[Any, PositionView], str | None] | None = None,
    ) -> None:
        super().__init__()
        self._name, self._plan, self._closes = name, plan, closes

    name = property(lambda self: self._name)
    timeframe = property(lambda _self: "1 day")  # type: ignore[assignment]
    min_warmup_bars = property(lambda _self: 1)

    def generate_signals(self, data: pd.DataFrame) -> Any:
        return self._plan(data)

    def exit_reason(self, data: pd.DataFrame) -> str | None:
        assert self.position is not None
        return self._closes(data, self.position) if self._closes is not None else None

    def on_fill(self, fill_event: dict[str, object]) -> None:
        pass


class _SameUniverse(BaseUniverseStrategy):
    """The universe strategy of the live run."""

    def __init__(self, name: str, plan: Callable[[Any], dict[str, Any]]) -> None:
        self._name, self._plan = name, plan  # the base class asks for the symbols
        super().__init__()

    name = property(lambda self: self._name)
    universe_symbols = property(lambda self: UNIVERSES[self._name][0])
    rebalance_frequency = property(lambda self: UNIVERSES[self._name][1])  # type: ignore[assignment]
    min_warmup_bars = property(lambda _self: 1)

    def generate_portfolio(self, universe_data: dict[str, pd.DataFrame]) -> Any:
        return self._plan(universe_data)

    def on_fill(self, fill_event: dict[str, object]) -> None:
        pass


def _trade_backtest(
    harness: Harness,
    market: Market,
    name: str | None = None,
    past: TradedPast | None = None,
    *,
    currencies: tuple[str, ...] = ("USD",),
) -> tuple[Records, StrategyBacktestResult]:
    """The run of all strategies, or of *name* alone over its *past*."""
    config = load_and_validate_config(harness.folder / "config.yaml")
    equity = Decimal(str(config.risk.initial_equity)) if past is None else past.terms[past.start].account_equity
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(market.days, Decimal(1))})  # as the simulated broker
    tester = StrategyBacktester(config, rates, initial_equity=equity, currencies=currencies)
    records = Records()
    rules = {"ruled": market.closing_rule(records.told)}
    items = [
        TradedStrategy(_Same(name, market.plan(name), rules.get(name)), weight, symbol, schedule)  # type: ignore[arg-type]
        for name, (symbol, schedule, weight) in STRATEGIES.items()
    ]
    items += [TradedStrategy(_SameUniverse(name, market.plan(name)), UNIVERSES[name][2]) for name in UNIVERSES]
    frames = {}
    for symbol, every_row in market.bars.items():
        rows = _without_gap(symbol, every_row)
        index = pd.DatetimeIndex([datetime(row[0].year, row[0].month, row[0].day, tzinfo=UTC) for row in rows])
        columns = ["open", "high", "low", "close", "volume"]
        frames[symbol] = pd.DataFrame([row[1:] for row in rows], columns=columns, index=index)
    if past is None:
        result = tester.run(items, frames, {"US": market.days}, market.days[HISTORY])
    else:
        items = [item for item in items if item.name == name]
        result = tester.run(items, frames, {"US": market.days}, past.start, past=past)

    for record in result.signals:
        wanted = float(record.wanted or 0)
        records.signals.append((record.day, record.strategy, record.outcome, record.reason, wanted))
        for order in record.orders:
            if order.fill_price is not None:
                key = record.day, record.symbol, order.action, float(order.fill_price)
                records.fills[key] += float(order.filled_quantity)
    for trade in result.trades:
        if trade.exit_reason in ("stop_loss", "take_profit"):
            side = "SELL" if trade.side == "long" else "BUY"
            records.fills[trade.exit_day, trade.symbol, side, float(trade.exit_price)] += float(trade.quantity)
    records.exits = [(t.strategy, t.symbol, float(t.quantity), t.exit_reason) for t in result.trades]
    for symbol in market.bars:
        held = 0.0
        for day in market.days[HISTORY:]:
            for (when, traded, side, _price), shares in records.fills.items():
                if (when, traded) == (day, symbol):
                    held += shares if side == "BUY" else -shares
            records.positions[day, symbol] = held
    records.equity = {day.day: float(day.equity) for day in result.portfolio}
    return records, result


# ── The comparison ───────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.5)


def _settings(harness: Harness) -> None:
    harness.config["risk"] |= {
        "kill_switch_max_drawdown_pct": 100.0,
        "daily_loss_limit": 1e9,
        "initial_equity": 50_000.0,
        "max_position_size": 20_000.0,
        "per_strategy_max_notional": 12_000.0,
        "per_strategy_max_contracts": 150,
        "concentration_limit_pct": 30.0,
    }
    harness.config["execution"]["universe_bracket_overrides"] = {"guarded": {"bracket_policy": "atr_bracket"}}
    # The simulated broker takes 1 dollar for each fill and has no spread.
    harness.config["backtest"]["default_slippage_bps"] = 0
    harness.config["backtest"]["transaction_costs"]["equities"] = {"rate": 0.0, "minimum": 1.0, "maximum_pct": 0.0}


@pytest.mark.parametrize("seed", [2, 5])
def test_backtest_and_live_make_the_same_trades(harness: Harness, seed: int) -> None:
    _settings(harness)
    market = _market(seed, 40)
    live = _trade_live(harness, market)
    backtest, result = _trade_backtest(harness, market)
    for day in market.days[HISTORY:]:
        for part in ("signals", "fills", "positions", "equity"):
            tested, traded = _of_day(getattr(backtest, part), day), _of_day(getattr(live, part), day)
            assert tested == traded, f"{part} on {day}\nbacktest: {tested}\nlive:     {traded}"
    assert backtest.told == live.told
    assert _shares_by_reason(backtest) == _shares_by_reason(live)

    # The scenario is worth something only if it covers the cases that matter.
    reasons = {record.reason and record.reason.split(", already used by ")[0] for record in result.signals}
    assert {"concentration_limit", "price_cap_exceeded", "insufficient_capital"} <= reasons
    assert [(finding.symbol, finding.kind) for finding in result.findings] == [(JUMP[0], "jump"), (GAP[0], "missing")]
    skipped = [record.strategy for record in result.signals if "daily bars to check" in str(record.reason)]
    assert skipped == ["rotate", "guarded"]
    exits = {trade.exit_reason for trade in result.trades}
    assert exits == {
        *("signal", "reversal", "stop_loss", "take_profit", "target_weight"),
        *("gained 2%", "four sessions"),
    }
    assert LESS_THAN_ONE_SHARE in reasons
    _check_that_levels_mattered(result)
    assert {trade.side for trade in result.trades} == {"long", "short"}

    _check_replays(harness, market, live)


def _check_that_levels_mattered(result: StrategyBacktestResult) -> None:
    waited = [(record, order) for record in result.signals for order in record.orders if order.entry_stop is not None]
    filled = [bool(order.filled_quantity) for _, order in waited if not order.refused]
    assert True in filled
    assert False in filled
    assert {"trend", "slow", "ruled", "rotate"} <= {record.strategy for record, _ in waited}
    assert any(record.strategy == "slow" and record.day.weekday() > 0 for record, _ in waited), "sent again"
    assert any(order.fill_price not in (None, order.entry_stop) for _, order in waited), "opened beyond the level"


def test_backtest_and_live_agree_with_a_limit_on_one_currency(harness: Harness) -> None:
    """The account counts in pounds, so every share here is dollar exposure."""
    _settings(harness)
    harness.config["risk"]["max_currency_exposure_pct"] = 40.0
    market = _market(2, 25, levels=False)  # more entries would meet the limit at once, and live has no fixed order then
    live = _trade_live(harness, market)
    backtest, result = _trade_backtest(harness, market, currencies=("GBP", "USD"))
    for day in market.days[HISTORY:]:
        for part in ("signals", "fills", "positions", "equity"):
            tested, traded = _of_day(getattr(backtest, part), day), _of_day(getattr(live, part), day)
            assert tested == traded, f"{part} on {day}\nbacktest: {tested}\nlive:     {traded}"
    refused = {record.reason for record in result.signals if str(record.reason).startswith("currency_exposure_limit")}
    assert "currency_exposure_limit, already used by swing, trend" in refused
    assert result.trades, "the limit does not stop everything"


def _check_replays(harness: Harness, market: Market, live: Records) -> None:
    """Each release alone over the days it traded does the same again, also from a later day with its position.

    Alone, it does not see that another strategy fills the limit for one
    symbol. From such a day on, the two cannot be compared.
    """
    databases = harness.folder / "data/live_state.sqlite", harness.folder / "data/audit.sqlite"
    began_with = days = 0
    for name in STRATEGIES | UNIVERSES:
        release_id = harness.releases().get(name).release_id
        for start in (None, market.days[HISTORY + 9], market.days[HISTORY + 24]):
            past = read_traded_past(name, release_id, *databases, base_currency="GBP", start=start)
            began_with += len(past.positions)
            replayed, _result = _trade_backtest(harness, market, name, past)
            traded = [record for record in live.signals if record[1] == name and record[0] >= past.start]
            for day in market.days[market.days.index(past.start) :]:
                same = _of_day(replayed.signals, day), _of_day(traded, day)
                if name not in ALONE and any("already used by" in str(reason) for *_, reason, _ in same[1]):
                    break
                days += 1
                assert same[0] == same[1], f"{name} from {past.start}, signals of {day}"
                fills = _of_day(replayed.fills, day), _of_day(_fills_of(harness, name), day)
                assert fills[0] == fills[1], f"{name} from {past.start}, fills of {day}"
    assert began_with > 5
    assert days > 300


def _fills_of(harness: Harness, name: str) -> dict[Fill, float]:
    fills: dict[Fill, float] = defaultdict(float)
    query = "SELECT trade_time, symbol, side, fill_price, quantity FROM strategy_trades WHERE strategy_name = ?"
    for at, symbol, side, price, quantity in harness.rows("live_state", query, name):
        fills[datetime.fromisoformat(at).date(), symbol, side, price] += quantity
    return fills


def _shares_by_reason(records: Records) -> dict[tuple[str, str, str], float]:
    """The backtest has one trade for each lot, live one row for each fill."""
    shares: dict[tuple[str, str, str], float] = defaultdict(float)
    for strategy, symbol, quantity, reason in records.exits:
        shares[strategy, symbol, reason] += quantity
    return shares


def _of_day(records: Any, day: date) -> Any:
    if isinstance(records, list):
        return sorted((record for record in records if record[0] == day), key=str)
    return {
        key: round(value, 6) for key, value in records.items() if day in (key if isinstance(key, tuple) else (key,))
    }
