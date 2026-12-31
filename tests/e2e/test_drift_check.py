"""R73, R101 and R103: the daily comparison with the backtest, through the real process."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
import pytest

from src.backtest.strategy_backtest import StrategyBacktester, TradedStrategy
from src.core.config import load_and_validate_config
from src.core.currency import ExchangeRates
from src.core.drift import Expected
from src.core.traded_past import read_traded_past
from src.execution.orchestration.broker_requests import BrokerRequests
from src.execution.orders import position_changes
from src.strategy.base import BaseStrategy
from src.strategy.base_universe import BaseUniverseStrategy
from tests.e2e.harness import signal
from tests.e2e.operator_api import running_api
from tests.e2e.test_alerts import _Told


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.strategy.models import PositionView
    from tests.e2e.harness import Atlas, Harness

EXPECTED = Expected(
    returns=[float(value) for value in np.random.default_rng(1).normal(0.0005, 0.003, 500)],
    closings=None,
    slippage_bps=5.0,
)
"""Falls of 2.4% and 3.9% in a year are reached by 20 and 1 of 100 such strategies."""

DAYS = [date(2026, 12, 29), date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)]


class _Market:
    """AAPL day by day. The strategy works with 20,000 and wants 190 shares or none."""

    def __init__(
        self,
        harness: Harness,
        *,
        closes: Callable[[Any, PositionView], str | None] | None = None,
        **rule: Any,
    ) -> None:
        self.harness, self.broker = harness, harness.broker
        self.target = 190.0
        self.told: list[float] = []
        harness.expected = EXPECTED
        harness.config["risk"]["per_strategy_max_contracts"] = 1000
        harness.add_strategy("trend", self._plan, weight=0.2, closes=closes)
        harness.config["drift"] = {"strategies": {"trend": rule}}
        self.broker.holidays.add(date(2027, 1, 1))
        self.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 28))

    def _plan(self, _data: Any) -> dict[str, Any]:
        return signal(self.target, stop=50.0, goal=200.0)

    async def morning(self, atlas: Atlas, day: date, held: float, *, opens: float) -> None:
        """Run the strategy of *day*, and open the market."""
        ran = "SELECT COUNT(*) FROM strategy_state WHERE last_run_date = ?"
        self.harness.set_time(f"{day}T09:00:00")
        await atlas.until(lambda: self.harness.rows("live_state", ran, str(day)) == [(1,)], f"the run of {day}")
        await atlas.settle(0.1)
        self.harness.set_time(f"{day}T09:30:00")
        self.broker.open_market(AAPL=opens)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == held, f"{held} shares on {day}")

    async def evening(self, atlas: Atlas, day: date, *, opened: float, close: float) -> None:
        """Close the market, and wait for the check of *day*."""
        await _close_market(self.harness, atlas, day, {"AAPL": (opened, close)})

    def checks(self) -> list[tuple[Any, ...]]:
        return _checks(self.harness)

    def prompts(self) -> list[tuple[Any, ...]]:
        return _prompts(self.harness)


def _checks(harness: Harness) -> list[tuple[Any, ...]]:
    query = "SELECT session_date, begins, daily_return, fall, level FROM drift_sessions ORDER BY id"
    return harness.rows("live_state", query)


def _prompts(harness: Harness) -> list[tuple[Any, ...]]:
    return harness.rows("live_state", "SELECT id, level, reason, done, answer, note FROM drift_prompts ORDER BY id")


def _sizes(harness: Harness) -> list[tuple[Any, ...]]:
    return harness.rows("live_state", "SELECT factor FROM size_changes ORDER BY id")


async def _close_market(harness: Harness, atlas: Atlas, day: date, prices: dict[str, tuple[float, float]]) -> None:
    """End the session of *day* at these opens and closes, and wait for its check."""
    for symbol, (opened, close) in prices.items():
        harness.broker.trade(symbol, close)
        harness.broker.bars[symbol].append((day, opened, max(opened, close), min(opened, close), close, 1_000_000.0))
    harness.set_time(f"{day}T16:00:00")
    harness.broker.close_market()
    harness.set_time(f"{day}T16:21:00")
    await atlas.until(lambda: _checks(harness)[-1][0] == str(day), f"the check of {day}")
    await atlas.settle(0.1)


def _fills(harness: Harness, name: str) -> dict[tuple[date, str, str], float]:
    """Shares that a strategy bought and sold in the account."""
    fills: dict[tuple[date, str, str], float] = defaultdict(float)
    query = "SELECT trade_time, symbol, side, quantity FROM strategy_trades WHERE strategy_name = ?"
    for at, symbol, side, quantity in harness.rows("live_state", query, name):
        fills[datetime.fromisoformat(at).date(), symbol, side] += quantity
    return dict(fills)


def _replayed(
    harness: Harness, item: TradedStrategy, start: date | None = None
) -> tuple[dict[tuple[date, str, str], float], dict[date, float]]:
    """What the backtest buys and sells over the days that were traded, and the shares held on the first day."""
    databases = harness.folder / "data/live_state.sqlite", harness.folder / "data/audit.sqlite"
    release = harness.releases().get(item.name).release_id
    past = read_traded_past(item.name, release, *databases, base_currency="GBP", start=start)
    config = load_and_validate_config(harness.folder / "config.yaml")
    frames, days = {}, set()
    for symbol in item.symbols:
        rows = harness.broker.bars[symbol]
        days |= {row[0] for row in rows}
        index = pd.DatetimeIndex([datetime(row[0].year, row[0].month, row[0].day, tzinfo=UTC) for row in rows])
        columns = ["open", "high", "low", "close", "volume"]
        frames[symbol] = pd.DataFrame([row[1:] for row in rows], columns=columns, index=index)
    sessions = sorted(days)
    rates = ExchangeRates({("GBP", "USD"): dict.fromkeys(sessions, Decimal(1))})
    equity = past.terms[past.start].account_equity
    tester = StrategyBacktester(config, rates, initial_equity=equity, currencies=("GBP",))
    result = tester.run([item], frames, {"US": sessions}, past.start, past=past)
    fills: dict[tuple[date, str, str], float] = defaultdict(float)
    for record in result.signals:
        for order in record.orders:
            if order.fill_price is not None and record.symbol is not None:
                fills[record.day, record.symbol, order.action] += float(order.filled_quantity)
    began = sum(float(lot.quantity) for position in past.positions for lot in position.lots)
    return dict(fills), {past.start: began}


class _Again(BaseStrategy):
    """Wants what the strategy of the live run wanted on the same mornings."""

    timeframe = "1 day"
    min_warmup_bars = 1
    name = "trend"

    def __init__(self, harness: Harness) -> None:
        super().__init__()
        query = "SELECT recorded_at, target_quantity FROM strategy_signals WHERE strategy_name = 'trend' ORDER BY id"
        rows = harness.rows("audit", query)
        self._wanted = {datetime.fromisoformat(at).date(): wanted for at, wanted in rows}

    def generate_signals(self, data: pd.DataFrame) -> Any:
        day = next(day for day in DAYS if day > data.index[-1].date())
        return signal(self._wanted[day], stop=50.0, goal=200.0)

    def on_fill(self, fill_event: dict[str, object]) -> None:
        pass


def test_an_automatic_strategy_is_halved_then_paused_and_goes_on_when_the_operator_says_so(harness: Harness) -> None:
    market = _Market(harness, drift_action="automatic")

    async def script(atlas: Atlas) -> None:
        api = await running_api(atlas, harness)
        await market.morning(atlas, DAYS[0], 190, opens=100.0)
        await market.evening(atlas, DAYS[0], opened=100.0, close=100.0)
        assert market.prompts() == []

        await market.morning(atlas, DAYS[1], 190, opens=100.0)
        await market.evening(atlas, DAYS[1], opened=100.0, close=97.0)
        ((_, level, reason, done, answer, _),) = market.prompts()
        assert (level, answer) == (1, None)
        assert reason.startswith("It has fallen 2.9% from its highest point")
        assert done == "Its new positions get half their size until half of the fall is made up"
        assert _sizes(harness) == [(0.5,)]

        market.target = 0.0
        await market.morning(atlas, DAYS[2], 0, opens=97.0)
        await market.evening(atlas, DAYS[2], opened=97.0, close=97.0)
        market.target = 190.0
        await market.morning(atlas, DAYS[3], 95, opens=97.0)
        assert sorted(o.remaining for o in harness.broker.working_orders()) == [95, 95]
        await market.evening(atlas, DAYS[3], opened=97.0, close=95.5)
        assert [(row[1], row[4]) for row in market.prompts()] == [(1, "replaced"), (2, None)]
        assert market.prompts()[-1][3].startswith("It is paused and opens nothing")
        status = await api.strategy()
        assert (status.state, status.reason) == ("paused", "drift check: fall of 4.3%, limit 3.9%")

        question = market.prompts()[-1][0]
        assert "why" in await api.refusal("drift-answer", prompt_id=question, answer="keep")
        answer = await api.do("drift-answer", prompt_id=question, answer="keep", note="the news is over")
        assert answer == "'trend' is active. It acts at its next run. From now on it is measured anew"
        assert market.prompts()[-1][4:] == ("keep", "the news is over")
        assert (await api.strategy()).state == "active"
        await market.morning(atlas, DAYS[4], 95, opens=95.5)
        await market.evening(atlas, DAYS[4], opened=95.5, close=95.5)
        await atlas.stop()

    assert harness.run(script, timeout=60) == 0
    harness.assert_consistent()
    assert market.checks()[1][2] == pytest.approx(-1 / 20_000)
    assert [row[1] for row in market.checks()] == [1, 0, 0, 0, 0, 1, 0], "resuming measures anew"
    assert _sizes(harness) == [(0.5,), (1.0,)]
    held = harness.rows("live_state", "SELECT symbol, factor, full_quantity, sent_quantity FROM position_sizes")
    assert held == [("AAPL", 0.5, 190.0, 95.0)], "what was opened at half size keeps it"
    costs = harness.rows("live_state", "SELECT session_date, reference_price, assumed_bps FROM drift_orders")
    assert costs == [("2026-12-29", 100.0, 5.0), ("2026-12-31", 97.0, 5.0), ("2027-01-04", 97.0, 5.0)]

    again, _ = _replayed(harness, TradedStrategy(_Again(harness), 0.2, "AAPL"))
    assert again == _fills(harness, "trend"), "the backtest trades the half size too"
    assert again[DAYS[3], "AAPL", "BUY"] == 95
    later, began = _replayed(harness, TradedStrategy(_Again(harness), 0.2, "AAPL"), DAYS[4])
    assert (later, began) == ({}, {DAYS[4]: 95.0}), "a position of half size is not filled up"


def test_with_alert_it_only_asks_and_the_answer_pauses(harness: Harness) -> None:
    market = _Market(harness)

    async def script(atlas: Atlas) -> None:
        api = await running_api(atlas, harness)
        await market.morning(atlas, DAYS[0], 190, opens=100.0)
        await market.evening(atlas, DAYS[0], opened=100.0, close=100.0)
        await market.morning(atlas, DAYS[1], 190, opens=100.0)
        await market.evening(atlas, DAYS[1], opened=100.0, close=97.0)
        await market.morning(atlas, DAYS[2], 190, opens=97.0)
        await market.evening(atlas, DAYS[2], opened=97.0, close=97.0)

        ((question, level, _, done, answer, _),) = market.prompts()
        assert (level, done, answer) == (1, None, None)
        assert (await api.strategy()).state == "active"
        assert _sizes(harness) == []

        await api.do("drift-answer", prompt_id=question, answer="pause")
        status = await api.strategy()
        assert (status.state, status.reason) == ("paused", "paused by the operator")
        assert market.prompts()[0][4] == "pause"
        await atlas.stop()

    assert harness.run(script, timeout=60) == 0
    harness.assert_consistent()


def test_half_size_survives_a_restart_and_the_closing_rule_closes_all_of_it(harness: Harness) -> None:
    leave = False
    told: list[float] = []

    def closes(_data: Any, position: PositionView) -> str | None:
        told.append(position.quantity)
        return "done" if leave else None

    market = _Market(harness, closes=closes, drift_action="automatic")

    async def halve(atlas: Atlas) -> None:
        await atlas.started()
        await market.morning(atlas, DAYS[0], 190, opens=100.0)
        await market.evening(atlas, DAYS[0], opened=100.0, close=100.0)
        await market.morning(atlas, DAYS[1], 190, opens=100.0)
        await market.evening(atlas, DAYS[1], opened=100.0, close=97.0)
        market.target = 0.0
        await market.morning(atlas, DAYS[2], 0, opens=97.0)
        await market.evening(atlas, DAYS[2], opened=97.0, close=97.0)
        market.target = 190.0
        await market.morning(atlas, DAYS[3], 95, opens=97.0)
        await market.evening(atlas, DAYS[3], opened=97.0, close=97.0)
        await atlas.stop()

    async def close(atlas: Atlas) -> None:
        nonlocal leave
        await atlas.started()
        assert atlas.held("trend", "AAPL") == 95
        told.clear()
        leave = True
        await market.morning(atlas, DAYS[4], 0, opens=97.0)
        await atlas.stop()

    assert harness.run(halve, timeout=60) == 0
    assert harness.run(close, timeout=60) == 0
    assert told == [190.0], "the strategy is told the full size"
    assert harness.broker.position("AAPL") == 0
    assert harness.broker.working_orders() == []
    assert _sizes(harness) == [(0.5,)]
    harness.assert_consistent()


def test_a_missing_daily_bar_does_not_stop_the_strategy(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    market = _Market(harness, drift_action="automatic")
    harness.notifier = notifier = _Told()
    original = BrokerRequests.daily_bars

    async def daily_bars(requests: BrokerRequests, contract: Any, sessions: int) -> list[dict[str, Any]]:
        if sessions == 5:  # what the drift check asks for
            return []
        return await original(requests, contract, sessions)

    monkeypatch.setattr(BrokerRequests, "daily_bars", daily_bars)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await market.morning(atlas, DAYS[0], 190, opens=100.0)
        market.broker.bars["AAPL"].append((DAYS[0], 100.0, 100.0, 97.0, 97.0, 1_000_000.0))
        market.broker.close_market()
        market.target = 0.0

        await market.morning(atlas, DAYS[1], 0, opens=97.0)

        assert any("IBKR has no daily bar of AAPL" in text for text in notifier.of("limits_unchecked"))
        await atlas.stop()

    assert harness.run(script, timeout=60) == 0
    assert [row[0] for row in market.checks()] == ["2026-12-28"]
    assert market.prompts() == []
    harness.assert_consistent()


def test_a_crash_right_after_the_pause_leaves_it_paused_and_asked(harness: Harness) -> None:
    market = _Market(harness, drift_action="automatic")

    async def fall_and_crash(atlas: Atlas) -> None:
        await atlas.started()
        await market.morning(atlas, DAYS[0], 190, opens=100.0)
        await market.evening(atlas, DAYS[0], opened=100.0, close=100.0)
        await market.morning(atlas, DAYS[1], 190, opens=100.0)
        await market.evening(atlas, DAYS[1], opened=100.0, close=95.0)
        harness.crash()

    async def again(atlas: Atlas) -> None:
        api = await running_api(atlas, harness)
        status = await api.strategy()
        assert status.state == "paused"
        assert (status.reason or "").startswith("drift check: ")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(fall_and_crash, timeout=60) == -1
    assert harness.run(again, timeout=60) == 0
    assert [row[1] for row in market.prompts() if row[4] is None] == [2]
    assert len(market.prompts()) == 1
    harness.assert_consistent()


def test_a_universe_strategy_at_half_size_keeps_what_it_holds_and_fills_up_later(  # noqa: PLR0915
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)
    symbols = ["AAA", "BBB", "CCC"]
    weights = {"AAA": 0.45, "BBB": 0.45}
    at_first = dict(weights)
    harness.expected = EXPECTED
    harness.config["risk"] |= {"per_strategy_max_contracts": 1000, "concentration_limit_pct": 100.0}
    harness.add_universe_strategy(
        "momentum", symbols, lambda _data: {"positions": weights, "confidence": 1.0, "metadata": {}}, weight=0.2
    )
    harness.config["drift"] = {"strategies": {"momentum": {"drift_action": "automatic"}}}
    harness.broker.holidays.add(date(2027, 1, 1))
    for symbol in symbols:
        harness.broker.add_history(symbol, [100.0] * 60, date(2026, 12, 28))

    def held(atlas: Atlas, symbol: str) -> float:
        return atlas.held("momentum", symbol)

    async def day(atlas: Atlas, when: date, prices: dict[str, float], closes: dict[str, float]) -> None:
        """Rebalance before the open of *when*, open the market at *prices*, and close at *closes*."""
        harness.set_time(f"{when}T09:00:00")
        ran = "SELECT COUNT(*) FROM strategy_state WHERE last_run_date = ?"
        before = len(harness.broker.sent)

        def done() -> bool:
            return harness.rows("live_state", ran, str(when)) == [(1,)]

        # Buys that need the money of sells wait for the open, and the run is done after them.
        await atlas.until(lambda: done() or len(harness.broker.sent) > before, f"the run of {when}")
        await atlas.settle()
        harness.set_time(f"{when}T09:30:00")
        harness.broker.open_market(**prices)
        await atlas.until(done, f"the end of the run of {when}")
        await atlas.settle()
        await _close_market(harness, atlas, when, {name: (prices[name], closes[name]) for name in symbols})

    level = dict.fromkeys(symbols, 100.0)
    fallen = level | {"AAA": 97.0, "BBB": 97.0}
    days: list[dict[str, float]] = []

    def snapshot(atlas: Atlas) -> None:
        days.append({symbol: held(atlas, symbol) for symbol in symbols})

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await day(atlas, DAYS[0], level, level)
        await day(atlas, DAYS[1], level, fallen)
        assert _sizes(harness) == [(0.5,)]
        snapshot(atlas)

        weights["CCC"] = 0.1
        harness.broker.sent.clear()
        await day(atlas, DAYS[2], fallen, fallen)
        snapshot(atlas)
        assert [sim.symbol for sim in harness.broker.sent if sim.order.action == "SELL" and sim.symbol != "CCC"] == []

        await day(atlas, DAYS[3], fallen, level)
        assert _sizes(harness) == [(0.5,), (1.0,)]
        snapshot(atlas)
        await day(atlas, DAYS[4], level, level)
        snapshot(atlas)
        await atlas.stop()

    assert harness.run(script, timeout=60) == 0
    after_fall, at_half, recovered, filled_up = days
    assert after_fall["AAA"] == after_fall["BBB"] == pytest.approx(90, abs=1)
    # Positions of full size are not halved: the lower price lets them grow by a few shares.
    assert (at_half["AAA"], at_half["BBB"]) == pytest.approx((after_fall["AAA"], after_fall["BBB"]), abs=3)
    assert min(at_half["AAA"], at_half["BBB"]) >= after_fall["AAA"]
    full = 0.1 * 20_000 / 100
    assert at_half["CCC"] == pytest.approx(full / 2, abs=1)
    assert recovered == at_half
    assert filled_up["CCC"] == pytest.approx(full, abs=1)
    assert (filled_up["AAA"], filled_up["BBB"]) == pytest.approx((90, 90), abs=3)
    harness.assert_consistent()

    class Again(BaseUniverseStrategy):
        name = "momentum"
        universe_symbols = symbols
        rebalance_frequency = "daily"
        min_warmup_bars = 1

        def generate_portfolio(self, universe_data: dict[str, pd.DataFrame]) -> Any:
            early = universe_data["AAA"].index[-1].date() < DAYS[1]
            return {"positions": at_first if early else weights, "confidence": 1.0, "metadata": {}}

        def on_fill(self, fill_event: dict[str, object]) -> None:
            pass

    again, _ = _replayed(harness, TradedStrategy(Again(), 0.2))
    assert again == _fills(harness, "momentum"), "the backtest trades the half size too"
