"""E1 to E7 and E13 of ``docs/specs/london-etfs/spec.md``: London funds through the real ``live.py``.

The account is in pounds and a pound costs 1.25 dollars. London is closed on
25 and 28 December 2026, so on Tuesday 29 December its last session was the 24th.
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import live
import pytest

from src.core.config import load_and_validate_config
from src.execution.orchestration import broker_requests, instruments
from src.execution.orders import liquidation, position_changes
from src.execution.orders.risk import KillSwitchMonitor
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness
    from tests.e2e.sim_broker import SimOrder

LONDON = ZoneInfo("Europe/London")
XMAS, MONDAY, TUESDAY, WEDNESDAY = date(2026, 12, 24), date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)
LSE = "LSEETF"


@pytest.fixture(autouse=True)
def _settings(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    broker = harness.broker
    broker.london = {"CSPX": "USD", "VUAG": "GBP", "VUSA": "GBP"}
    broker.london_holidays = {date(2026, 12, 25), MONDAY, date(2027, 1, 1)}
    broker.london_half_days = {date(2026, 12, 31)}
    broker.holidays = {date(2026, 12, 25), date(2027, 1, 1)}
    broker.pound_in_dollars = 1.25
    harness.config["risk"] |= {"per_strategy_max_contracts": 5_000, "kill_switch_max_drawdown_pct": 50.0}
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(liquidation, "STEP_SECONDS", 0.4)
    monkeypatch.setitem(KillSwitchMonitor.__init__.__kwdefaults__, "evaluation_interval_seconds", 1.0)


def _london(harness: Harness, text: str) -> None:
    harness.set_time(text, LONDON)


class _Plan:
    """Wants *target* shares, or nothing new while it is ``None``, and remembers the last bar of each run."""

    def __init__(self, target: float | None, stop: float, goal: float, **extra: Any) -> None:
        self.target, self.stop, self.goal = target, stop, goal
        self.extra = extra
        self.days: list[date] = []

    def __call__(self, data: Any) -> dict[str, Any]:
        self.days.append(data.index[-1].date())
        if self.target is None:
            return signal(0, side=0, stop=self.stop, goal=self.goal)
        return signal(self.target, side=1, stop=self.stop, goal=self.goal) | self.extra


def _add(
    harness: Harness, name: str, symbol: str, plan: _Plan, close: float, last: date = XMAS, **options: Any
) -> None:
    harness.add_strategy(name, plan, symbol=symbol, **options)
    harness.broker.add_history(symbol, [close] * 60, last)


def _idle() -> _Plan:
    return _Plan(None, stop=1, goal=1)


def _describe(sim: SimOrder) -> tuple[str, str, float, str, float, str]:
    order = sim.order
    price = {"LMT": order.lmtPrice, "STP": order.auxPrice}.get(order.orderType, 0.0)
    return sim.symbol, order.action, sim.quantity, order.orderType, price, order.tif


def _sent(harness: Harness, since: int = 0) -> list[tuple[str, str, float, str, float, str]]:
    return [_describe(sim) for sim in harness.broker.sent[since:]]


def _contracts(harness: Harness) -> set[tuple[str, str, str]]:
    return {(sim.symbol, sim.contract.currency, sim.contract.primaryExchange) for sim in harness.broker.sent}


def _working(harness: Harness) -> list[tuple[str, str, float, str, float, str]]:
    return sorted(_describe(sim) for sim in harness.broker.working_orders())


def _signals(harness: Harness, strategy: str) -> list[tuple[str, str | None]]:
    query = "SELECT outcome, reason FROM strategy_signals WHERE strategy_name = ? ORDER BY id"
    return harness.rows("audit", query, strategy)  # type: ignore[return-value]


# ── E1: a whole trade ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Trade:
    """One trade worked out by hand: what the strategy wants, what goes to IBKR, and what is left of 100,000 pounds."""

    symbol: str
    close: float
    stop: float
    goal: float
    entry: float
    stop_sent: float
    goal_sent: float
    shares: int
    opens: float
    sells_at: float
    equity: float


@pytest.mark.parametrize(
    "trade",
    [
        # 112.25 + 2% = 114.495, in steps of 0.02. 100 shares earn 200 pounds, and each order costs 1 pound.
        _Trade("VUAG", 112.25, 101.11, 123.45, 114.48, 101.12, 123.46, 100, 113.0, 115.0, 100_000 + 100 * 2 - 2),
        # 800.25 + 2% = 816.255, in cents. 10 shares earn 150 dollars and pay 2, at 0.80 pounds each.
        _Trade("CSPX", 800.25, 720.126, 900.004, 816.25, 720.13, 900.0, 10, 805.0, 820.0, 100_000 + (150 - 2) * 0.8),
    ],
    ids=lambda trade: trade.symbol,
)
def test_a_whole_london_trade(harness: Harness, trade: _Trade) -> None:
    """Run at 07:15 on the close of the 24th, a day limit, the fill at 08:00, and the exit at the next auction."""
    symbol, shares, opens, sells_at = trade.symbol, trade.shares, trade.opens, trade.sells_at
    plan = _Plan(shares, trade.stop, trade.goal)
    _add(harness, "uk", symbol, plan, trade.close)
    _london(harness, "2026-12-29T07:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        assert plan.days == []
        _london(harness, "2026-12-29T07:15:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the bracket")
        assert _sent(harness) == [
            (symbol, "BUY", shares, "LMT", trade.entry, "DAY"),
            (symbol, "SELL", shares, "LMT", trade.goal_sent, "GTC"),
            (symbol, "SELL", shares, "STP", trade.stop_sent, "GTC"),
        ]
        _london(harness, "2026-12-29T08:00:00")
        harness.broker.open_market("LONDON", **{symbol: opens})
        await atlas.until(lambda: atlas.held("uk", symbol) == shares, "the entry")
        await atlas.settle()
        _london(harness, "2026-12-29T16:30:00")
        harness.broker.close_market("LONDON")

        plan.target = 0
        harness.broker.add_history(symbol, [opens] * 60, TUESDAY)
        _london(harness, "2026-12-30T07:15:00")
        await atlas.until(lambda: len(harness.broker.sent) == 4, "the exit")
        assert _sent(harness, 3) == [(symbol, "SELL", shares, "MTL", 0.0, "AUC")]
        _london(harness, "2026-12-30T08:00:00")
        harness.broker.open_market("LONDON", **{symbol: sells_at})
        await atlas.until(lambda: atlas.held("uk", symbol) == 0, "the exit's fill")
        await atlas.settle()
        assert await atlas.equity() == pytest.approx(trade.equity)
        await atlas.stop()

    assert harness.run(script) == 0
    assert plan.days == [XMAS, TUESDAY]
    assert [fill.price for fill in harness.broker.fills] == [opens, sells_at]
    assert _contracts(harness) == {(symbol, harness.broker.london[symbol], LSE)}
    assert harness.broker.rejected == []
    assert harness.broker.working_orders() == []
    harness.assert_consistent()


def test_the_rest_of_an_auction_exit_is_chased_after_five_minutes(harness: Harness) -> None:
    """40 of 100 fill in the auction. The limit that IBKR leaves at 115 is replaced by one 1% lower, on a step."""
    plan = _Plan(100, 101.11, 123.45)
    _add(harness, "uk", "VUAG", plan, 112.25)
    _london(harness, "2026-12-29T07:15:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the bracket")
        _london(harness, "2026-12-29T08:00:00")
        harness.broker.open_market("LONDON", VUAG=113.0)
        await atlas.until(lambda: atlas.held("uk", "VUAG") == 100, "the entry")
        await atlas.settle()
        harness.broker.close_market("LONDON")
        plan.target = 0
        harness.broker.add_history("VUAG", [113.0] * 60, TUESDAY)
        _london(harness, "2026-12-30T07:15:00")
        await atlas.until(lambda: len(harness.broker.sent) == 4, "the exit")
        harness.broker.faults.auction_fills = 40
        _london(harness, "2026-12-30T08:00:00")
        harness.broker.open_market("LONDON", VUAG=115.0)
        await atlas.until(lambda: atlas.held("uk", "VUAG") == 60, "the part of the auction")
        await atlas.settle()
        assert _working(harness) == [("VUAG", "SELL", 100, "LMT", 115.0, "DAY")]
        _london(harness, "2026-12-30T08:05:00")
        await atlas.until(lambda: atlas.held("uk", "VUAG") == 0, "the rest")
        await atlas.stop()

    assert harness.run(script) == 0
    # 115 less 1% is 113.85, and the nearest step of 0.02 is 113.86.
    assert _sent(harness)[4] == ("VUAG", "SELL", 60, "LMT", 113.86, "DAY")
    assert harness.broker.rejected == []
    harness.assert_consistent()


# ── E2: two markets on one day ───────────────────────────────────────────────


async def _lose_after_the_open(harness: Harness, atlas: Atlas) -> None:
    """The day of the 30th starts with 99,999 pounds. At 08:30 London the 100 VUAG lose 1,100 of them."""

    def day_start() -> Any:
        assert atlas.execution_manager is not None
        saved = atlas.execution_manager._state_persistence.load_daily_session()
        return saved if saved is not None and saved.session_date == WEDNESDAY else None

    start = await atlas.until(day_start, "the day of the 30th")
    assert float(start.start_equity) == pytest.approx(100_000 - 1)
    _london(harness, "2026-12-30T08:30:00")
    harness.broker.trade("VUAG", 102.0)
    await atlas.until(lambda: atlas.daily_breaker is not None and atlas.daily_breaker.is_halted, "the halt")


def test_each_market_runs_at_its_own_time_and_the_day_of_the_loss_limit_begins_in_london(harness: Harness) -> None:
    harness.config["risk"]["daily_loss_limit"] = 1_000
    us, uk = _Plan(None, 90, 120), _Plan(100, 90, 130)
    _add(harness, "us", "AAPL", us, 100.0, MONDAY, weight=0.5)
    _add(harness, "uk", "VUAG", uk, 112.25, weight=0.5)
    _london(harness, "2026-12-29T06:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        _london(harness, "2026-12-29T07:15:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the London bracket")
        assert (us.days, uk.days) == ([], [XMAS])
        _london(harness, "2026-12-29T08:00:00")
        harness.broker.open_market("LONDON", VUAG=113.0)
        await atlas.until(lambda: atlas.held("uk", "VUAG") == 100, "the entry")
        harness.set_time("2026-12-29T09:00:00")
        await atlas.until(lambda: us.days, "the US run")
        await atlas.settle()
        assert (us.days, uk.days) == ([MONDAY], [XMAS])
        harness.broker.close_market("LONDON")

        us.target = 10
        harness.broker.add_history("VUAG", [113.0] * 60, TUESDAY)
        harness.broker.add_history("AAPL", [100.0] * 60, TUESDAY)
        _london(harness, "2026-12-30T07:15:00")
        await atlas.until(lambda: len(uk.days) == 2, "the second London run")
        _london(harness, "2026-12-30T08:00:00")
        harness.broker.open_market("LONDON", VUAG=113.0)

        # It is 03:00 in New York, and the new day has begun.
        await _lose_after_the_open(harness, atlas)
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(us.days) == 2, "the second US run")
        await atlas.settle()
        assert _signals(harness, "us")[-1] == ("rejected", "daily_halt_active")
        assert len(harness.broker.sent) == 3

        harness.broker.close_market("LONDON")
        uk.target = 150
        harness.broker.add_history("VUAG", [102.0] * 60, WEDNESDAY)
        harness.broker.add_history("AAPL", [100.0] * 60, WEDNESDAY)
        _london(harness, "2026-12-31T07:15:00")
        await atlas.until(lambda: len(harness.broker.sent) > 3, "the London entry of the next day")
        await atlas.stop()

    assert harness.run(script, timeout=30) == 0
    assert uk.days == [XMAS, TUESDAY, WEDNESDAY]
    assert _sent(harness, 3)[0] == ("VUAG", "BUY", 50, "LMT", 104.04, "DAY")
    assert _signals(harness, "uk")[-1] == ("submitted", None)
    assert harness.broker.rejected == []


# ── E3: one market closed ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("day", "last", "runs"),
    [("2026-12-28", XMAS, "us"), ("2026-07-03", date(2026, 7, 2), "uk")],
    ids=["london-closed", "new-york-closed"],
)
def test_only_the_strategies_of_the_open_market_run(harness: Harness, day: str, last: date, runs: str) -> None:
    harness.broker.holidays.add(date(2026, 7, 3))
    plans = {"us": _Plan(None, 90, 120), "uk": _Plan(None, 90, 130)}
    _london(harness, f"{day}T06:00:00")
    _add(harness, "us", "AAPL", plans["us"], 100.0, last, weight=0.5)
    _add(harness, "uk", "VUAG", plans["uk"], 112.0, last, weight=0.5)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        _london(harness, f"{day}T07:15:00")
        await atlas.settle(0.5)
        harness.set_time(f"{day}T09:00:00")
        await atlas.until(lambda: plans[runs].days, "the run")
        await atlas.settle(0.5)
        await atlas.stop()

    assert harness.run(script) == 0
    assert {name: plan.days for name, plan in plans.items()} == {"us": [], "uk": []} | {runs: [last]}


# ── E4 and E5: what closes or protects a London position ─────────────────────


_STOPPED = {
    # symbol: price paid, stop and target wanted, which are no steps, and what goes to IBKR
    "VUAG": (112.0, 101.11, 123.45, 101.12, 123.46),
    "CSPX": (800.0, 720.126, 900.004, 720.13, 900.0),
}


def _both_markets(harness: Harness, symbol: str = "VUAG") -> None:
    """``trend`` in New York and ``uk`` in London, which send nothing by themselves. 15:00 London, both open."""
    harness.allow_orders(weight=0.5)
    _add(harness, "uk", symbol, _idle(), _STOPPED[symbol][0], schedule="weekly", weight=0.5)
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)
    harness.set_time("2026-12-29T10:00:00")


async def _buy_in_london(harness: Harness, atlas: Atlas, symbol: str = "VUAG", shares: int = 100) -> None:
    price, stop, goal, _, _ = _STOPPED[symbol]
    await atlas.started()
    harness.broker.open_market("LONDON", **{symbol: price})
    result = await atlas.want(shares, symbol, strategy="uk", last=price, stop=stop, goal=goal)
    assert result.status == "submitted"
    await atlas.until(lambda: atlas.held("uk", symbol) == shares, "the London entry")
    await atlas.settle()


@pytest.mark.parametrize("open_market", ["LONDON", "US"])
def test_kill_switch_with_positions_in_both_markets(harness: Harness, open_market: str) -> None:
    """The open market's order is 1% through and fills. The other starts at 5% and waits, good till cancelled."""
    _both_markets(harness)

    async def script(atlas: Atlas) -> None:
        await _buy_in_london(harness, atlas)
        harness.broker.open_market(AAPL=100.0)
        assert (await atlas.want(100)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the US entry")
        harness.broker.trade("VUAG", 113.0)
        await atlas.settle()
        if open_market == "LONDON":
            harness.broker.close_market()
            _london(harness, "2026-12-30T09:00:00")
        else:
            harness.broker.close_market("LONDON")
            harness.set_time("2026-12-29T12:00:00")
        harness.broker.sent.clear()
        (harness.folder / "data/KILLSWITCH_PAPER").touch()
        await atlas.until(lambda: atlas.kill_switch_event.is_set(), "the kill switch")

    assert harness.run(script, timeout=30) == 1
    # 113 less 1% and 5% are 111.87 and 107.35, and the nearest steps of 0.02 are 111.88 and 107.36.
    vuag, aapl = (111.88, 95.0) if open_market == "LONDON" else (107.36, 99.0)
    assert sorted(_sent(harness)) == [
        ("AAPL", "SELL", 100, "LMT", aapl, "GTC"),
        ("VUAG", "SELL", 100, "LMT", vuag, "GTC"),
    ]
    assert _contracts(harness) == {("AAPL", "USD", ""), ("VUAG", "GBP", LSE)}
    assert harness.broker.rejected == []
    still_open, closed = ("AAPL", "VUAG") if open_market == "LONDON" else ("VUAG", "AAPL")
    assert (harness.broker.position(closed), harness.broker.position(still_open)) == (0, 100)
    assert [sim.symbol for sim in harness.broker.working_orders()] == [still_open]
    harness.broker.open_market("US" if still_open == "AAPL" else "LONDON")
    assert harness.broker.position(still_open) == 0
    assert harness.broker.working_orders() == []


def _restart(harness: Harness) -> int:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(0.5)
        await atlas.stop()

    return harness.run(script)


def _bought_and_stopped(harness: Harness, symbol: str) -> None:
    async def script(atlas: Atlas) -> None:
        await _buy_in_london(harness, atlas, symbol, _SHARES[symbol])
        await atlas.stop()

    _both_markets(harness, symbol)
    assert harness.run(script) == 0


_SHARES = {"VUAG": 100, "CSPX": 10}


def _protected(symbol: str) -> list[tuple[str, str, float, str, float, str]]:
    *_, stop, goal = _STOPPED[symbol]
    shares = _SHARES[symbol]
    return [(symbol, "SELL", shares, "LMT", goal, "GTC"), (symbol, "SELL", shares, "STP", stop, "GTC")]


@pytest.mark.parametrize("symbol", ["VUAG", "CSPX"])
def test_restart_leaves_a_protected_london_position_alone(harness: Harness, symbol: str) -> None:
    _bought_and_stopped(harness, symbol)
    harness.broker.sent.clear()
    cancels = harness.broker.calls.count("cancelOrder")

    assert _restart(harness) == 0

    assert harness.broker.sent == []
    assert harness.broker.calls.count("cancelOrder") == cancels
    assert _working(harness) == _protected(symbol)
    harness.assert_consistent()


@pytest.mark.parametrize("symbol", ["VUAG", "CSPX"])
def test_restart_restores_a_missing_london_stop(harness: Harness, symbol: str) -> None:
    _bought_and_stopped(harness, symbol)
    (lost,) = (sim for sim in harness.broker.working_orders() if sim.order.orderType == "STP")
    harness.broker.cancel_as_broker(lost.order_id)

    assert _restart(harness) == 0

    assert _working(harness) == _protected(symbol)
    assert harness.broker.rejected == []
    harness.assert_consistent()


@pytest.mark.parametrize(
    ("symbol", "price", "sent"),
    # 1% below 113 is 111.87, and the step is 0.02
    [("VUAG", 113.0, 111.88), ("CSPX", 805.0, 796.95)],
)
def test_a_london_position_can_be_flattened_after_london_left_the_configuration(
    harness: Harness, symbol: str, price: float, sent: float
) -> None:
    _bought_and_stopped(harness, symbol)
    harness.config["execution"]["strategies"].remove("uk")
    del harness.config["capital"]["strategy_weights"]["uk"]
    harness.broker.sent.clear()

    async def flatten(atlas: Atlas) -> None:
        await atlas.started()
        assert atlas.held("uk", symbol) == _SHARES[symbol]
        harness.broker.trade(symbol, price)
        await atlas.settle()
        config = load_and_validate_config(harness.folder / "config.yaml")
        args = argparse.Namespace(strategy="uk", symbol=symbol, quantity=None)
        assert await live._run_cli_command(config, "flatten", args) == 0
        await atlas.until(lambda: atlas.held("uk", symbol) == 0, "the exit")
        await atlas.stop()

    assert harness.run(flatten) == 0
    assert _sent(harness) == [(symbol, "SELL", _SHARES[symbol], "LMT", sent, "DAY")]
    assert _contracts(harness) == {(symbol, harness.broker.london[symbol], LSE)}
    assert harness.broker.working_orders() == []
    harness.assert_consistent()


# ── E6: universe ─────────────────────────────────────────────────────────────


class _Weights:
    def __init__(self, **weights: float) -> None:
        self.weights = weights
        self.days: list[dict[str, date]] = []

    def __call__(self, data: dict[str, Any]) -> dict[str, Any]:
        self.days.append({symbol: bars.index[-1].date() for symbol, bars in data.items()})
        return {"positions": self.weights, "confidence": 1.0, "metadata": {}, "limit_prices": {}}


def _basket(harness: Harness, plan: _Weights, closes: dict[str, float]) -> None:
    harness.config["execution"]["listings"]["VUKE"] = {"primary_exchange": LSE, "currency": "GBP", "market": "LONDON"}
    harness.broker.london["VUKE"] = "GBP"
    harness.config["risk"] |= {
        "per_strategy_max_notional": 100_000,
        "max_position_size": 100_000,
        "concentration_limit_pct": 100.0,
    }
    harness.add_universe_strategy("basket", list(closes), plan)
    for symbol, close in closes.items():
        harness.broker.add_history(symbol, [close] * 60, XMAS if symbol in harness.broker.london else MONDAY)


def test_a_london_universe_sells_at_the_auction_and_then_buys(harness: Harness) -> None:
    plan = _Weights(VUAG=0.5, VUKE=0.4)
    _basket(harness, plan, {"VUAG": 112.25, "VUKE": 50.0})
    _london(harness, "2026-12-29T07:15:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 2, "the first orders")
        # Half of 100,000 pounds at 112.25 is 445 shares, and 0.4 of them at 50 are 800. The dollar rate has no part.
        assert sorted(_sent(harness)) == [
            ("VUAG", "BUY", 445, "LMT", 114.48, "DAY"),
            ("VUKE", "BUY", 800, "LMT", 51.0, "DAY"),
        ]
        _london(harness, "2026-12-29T08:00:00")
        harness.broker.open_market("LONDON", VUAG=113.0, VUKE=50.0)
        await atlas.until(lambda: atlas.held("basket", "VUKE") == 800, "the first portfolio")
        await atlas.settle()
        harness.broker.close_market("LONDON")

        plan.weights = {"VUAG": 0.2, "VUKE": 0.7}
        harness.broker.add_history("VUAG", [113.0] * 60, TUESDAY)
        harness.broker.add_history("VUKE", [50.0] * 60, TUESDAY)
        _london(harness, "2026-12-30T07:15:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the sell")
        await atlas.settle()
        # Equity is 99,998 pounds: 176 VUAG stay, and VUKE grows to 1,399.
        assert _sent(harness, 2) == [("VUAG", "SELL", 269, "MTL", 0.0, "AUC")]
        _london(harness, "2026-12-30T08:00:00")
        harness.broker.open_market("LONDON", VUAG=113.0, VUKE=50.0)
        await atlas.until(lambda: atlas.held("basket", "VUKE") == 1399, "the buy after the sell")
        assert atlas.held("basket", "VUAG") == 176
        await atlas.stop()

    assert harness.run(script, timeout=40) == 0
    assert _sent(harness, 3) == [("VUKE", "BUY", 599, "LMT", 51.0, "DAY")]
    assert plan.days == [dict.fromkeys(("VUAG", "VUKE"), XMAS), dict.fromkeys(("VUAG", "VUKE"), TUESDAY)]
    assert harness.broker.rejected == []
    assert harness.broker.working_orders() == []
    harness.assert_consistent()


def test_a_universe_of_both_markets_does_not_trade(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    plan = _Weights(VUAG=0.5, AAA=0.4)
    _basket(harness, plan, {"VUAG": 112.0, "AAA": 100.0})
    _london(harness, "2026-12-29T07:15:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.set_time("2026-12-29T09:00:00")
        await atlas.settle(0.5)
        await atlas.stop()

    assert harness.run(script) == 0
    assert (plan.days, harness.broker.sent) == ([], [])
    assert "it trades symbols from London and New York, which open at different times" in caplog.text


# ── E7: pounds and dollars together ──────────────────────────────────────────


def test_equity_capital_and_concentration_of_a_pound_and_a_dollar_position(harness: Harness) -> None:
    """100 AAPL at 100 dollars go to 110, and 100 VUAG at 112 pounds go to 120. A dollar is 0.80 pounds."""
    harness.allow_orders(weight=0.8)
    _add(harness, "uk", "VUAG", _idle(), 112.0, schedule="weekly", weight=0.2)
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)
    harness.set_time("2026-12-29T10:00:00")
    equity = 100_000 + 100 * 10 * 0.8 + 100 * 8 - 1 * 0.8 - 1

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market("LONDON", VUAG=112.0)
        harness.broker.open_market(AAPL=100.0)
        assert (await atlas.want(100)).status == "submitted"
        assert (await atlas.want(100, "VUAG", last=112.0, stop=101.0, goal=130.0)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "VUAG") == atlas.held("trend", "AAPL") == 100, "the entries")
        harness.broker.trade("AAPL", 110.0)
        harness.broker.trade("VUAG", 120.0)
        await atlas.settle(1.5)  # longer than one equity check
        assert await atlas.equity() == pytest.approx(equity)
        assert atlas.shutdown_manager is not None
        allocator = atlas.shutdown_manager._capital_allocator
        assert allocator is not None
        capital = allocator.get_capital_summary("trend")
        used = 100 * 110 * 0.8 + 100 * 120
        assert float(capital.exposure) == pytest.approx(used)
        assert float(capital.allocated) == pytest.approx(equity * 0.8)
        assert float(capital.available) == pytest.approx(equity * 0.8 - used)
        # Gate 6 allows 30% of equity, 30,479 pounds: 253 VUAG at 120 pounds, and 346 AAPL at 88 pounds.
        for symbol, price, most in (("VUAG", 120.0, 253), ("AAPL", 110.0, 346)):
            over = await atlas.want(most + 1, symbol, last=price, stop=101.0, goal=130.0)
            assert over.rejection_reason == "concentration_limit", symbol
            at_most = await atlas.want(most, symbol, last=price, stop=101.0, goal=130.0)
            assert at_most.status == "submitted", symbol
            await atlas.until(lambda s=symbol, n=most: atlas.held("trend", s) == n, f"{symbol} at the limit")
        await atlas.stop()

    assert harness.run(script, timeout=30) == 0
    assert harness.broker.rejected == []
    harness.assert_consistent()


@pytest.mark.parametrize(
    ("symbol", "close", "shares"),
    [("VUAG", 112.25, 178), ("CSPX", 800.25, 31)],  # 20,000 / 112.25 pounds, and 20,000 / (800.25 x 0.80) pounds
)
def test_a_share_of_the_capital_is_counted_in_the_currency_of_the_fund(
    harness: Harness, symbol: str, close: float, shares: int
) -> None:
    plan = _Plan(1, close * 0.9, close * 1.2, capital_share=0.2)
    _add(harness, "uk", symbol, plan, close)
    _london(harness, "2026-12-29T07:15:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the bracket")
        await atlas.stop()

    assert harness.run(script) == 0
    assert [sim.quantity for sim in harness.broker.sent] == [shares] * 3
    assert harness.broker.rejected == []


# ── E13: one fund of the group ───────────────────────────────────────────────


def _two_sp500_funds(harness: Harness) -> tuple[_Plan, _Plan]:
    first, second = _Plan(10, 700, 900), _Plan(100, 101, 130)
    _add(harness, "first", "CSPX", first, 800.0, weight=0.5)
    _add(harness, "second", "VUAG", second, 112.0, weight=0.5)
    _london(harness, "2026-12-29T07:15:00")
    return first, second


def test_a_second_fund_of_the_group_is_refused_at_start(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    _first, second = _two_sp500_funds(harness)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the first fund's bracket")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert second.days == []
    assert {sim.symbol for sim in harness.broker.sent} == {"CSPX"}
    reason = "VUAG holds the same as CSPX, which first trades. An account trades only one of them"
    assert f"Strategy 'second' does not trade: {reason}" in caplog.text


def test_the_second_fund_waits_until_the_first_is_closed(harness: Harness) -> None:
    """The configuration changes from CSPX to VUAG while the CSPX entry works."""
    _first, second = _two_sp500_funds(harness)
    harness.config["shutdown"]["leave_orders_on_exchange"] = True
    strategies = harness.config["execution"]["strategies"]
    strategies.remove("second")

    async def enter(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the CSPX bracket")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(enter) == 0
    strategies[:] = ["second"]
    _london(harness, "2026-12-29T07:30:00")

    async def change_over(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(second.days) == 1, "the run while the entry works")
        await atlas.settle()
        assert _signals(harness, "second") == [("rejected", "other_fund_of_the_group, already used by first")]
        _london(harness, "2026-12-29T08:00:00")
        harness.broker.open_market("LONDON", CSPX=800.0)
        await atlas.until(lambda: atlas.held("first", "CSPX") == 10, "the CSPX fill")
        harness.broker.close_market("LONDON")

        for symbol, close in (("CSPX", 800.0), ("VUAG", 112.0)):
            harness.broker.add_history(symbol, [close] * 60, TUESDAY)
        _london(harness, "2026-12-30T07:15:00")
        await atlas.until(lambda: len(second.days) == 2, "the run while CSPX is held")
        await atlas.settle()
        assert _signals(harness, "second")[-1] == ("rejected", "other_fund_of_the_group, already used by first")
        assert len(harness.broker.sent) == 3

        _london(harness, "2026-12-30T10:00:00")
        harness.broker.open_market("LONDON")
        config = load_and_validate_config(harness.folder / "config.yaml")
        args = argparse.Namespace(strategy="first", symbol="CSPX", quantity=None)
        assert await live._run_cli_command(config, "flatten", args) == 0
        await atlas.until(lambda: atlas.held("first", "CSPX") == 0, "the CSPX exit")
        await atlas.settle()
        harness.broker.close_market("LONDON")

        for symbol, close in (("CSPX", 800.0), ("VUAG", 112.0)):
            harness.broker.add_history(symbol, [close] * 60, WEDNESDAY)
        _london(harness, "2026-12-31T07:15:00")
        await atlas.until(lambda: any(sim.symbol == "VUAG" for sim in harness.broker.sent), "the VUAG entry")
        await atlas.stop()

    assert harness.run(change_over, timeout=40) == 0
    assert _signals(harness, "second")[-1] == ("submitted", None)
    assert harness.broker.rejected == []


# ── What IBKR does not give ──────────────────────────────────────────────────


@pytest.mark.parametrize("missing", ["market_rule", "calendar"])
def test_without_what_ibkr_must_say_about_london_only_new_york_trades(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, missing: str
) -> None:
    monkeypatch.setattr(broker_requests, "_CONTRACT_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(instruments, "_RETRY_SECONDS", 0.05)
    caplog.set_level(logging.INFO)
    if missing == "market_rule":
        harness.broker.faults.no_market_rule = {"VUAG"}
    else:
        harness.broker.unknown_symbols = {"CSPX"}
    us, uk = _Plan(10, 90, 120), _Plan(100, 101, 130)
    _add(harness, "us", "AAPL", us, 100.0, MONDAY, weight=0.5)
    _add(harness, "uk", "VUAG", uk, 112.0, weight=0.5)
    _london(harness, "2026-12-29T07:15:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(1.0)
        _london(harness, "2026-12-29T07:45:00")
        await atlas.settle()
        harness.set_time("2026-12-29T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the US bracket")
        await atlas.stop()

    assert harness.run(script) == 0
    assert (uk.days, us.days) == ([], [MONDAY])
    assert {sim.symbol for sim in harness.broker.sent} == {"AAPL"}
    says = {
        "market_rule": "Strategy 'uk' is not activated: IBKR did not answer about VUAG",
        "calendar": "No trading calendar of London from IBKR, so no strategy runs there today",
    }
    assert says[missing] in caplog.text
