"""Why positions close, what strategies are told about them, and sizes as a share of the capital."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from src.execution.orders import position_changes
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from src.strategy.models import PositionView
    from tests.e2e.harness import Atlas, Harness


MONDAY, TUESDAY, WEDNESDAY = date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)

LONG = signal(10, stop=90, goal=120)
NOTHING = {**LONG, "signal": 0}


class _Strategy:
    """Wants one thing after the other, one for each run, and closes for *reason*."""

    def __init__(self, *wishes: dict[str, Any], reason: str | None = None) -> None:
        self.wishes = list(wishes)
        self.reason = reason
        self.asked: list[date] = []
        self.told: list[PositionView] = []

    def plan(self, data: Any) -> dict[str, Any]:
        self.asked.append(data.index[-1].date())
        return self.wishes.pop(0) if len(self.wishes) > 1 else self.wishes[0]

    def closes(self, _data: Any, position: PositionView) -> str | None:
        self.told.append(position)
        return self.reason


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)


def _add(harness: Harness, strategy: _Strategy, **options: Any) -> None:
    harness.add_strategy("trend", strategy.plan, closes=strategy.closes, **options)
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)


async def _enter(harness: Harness, atlas: Atlas, held: float = 10) -> None:
    """The run before Tuesday's open, and the fill."""
    await atlas.started()
    await atlas.until(lambda: harness.broker.sent, "the entry order")
    harness.set_time("2026-12-29T09:30:00")
    harness.broker.open_market(AAPL=100.0)
    await atlas.until(lambda: atlas.held("trend", "AAPL") == held, "the entry")
    await atlas.settle()


async def _next_morning(harness: Harness, atlas: Atlas, day: date = WEDNESDAY) -> None:
    """Close the market and wait for the run before the open of *day*."""
    harness.broker.close_market()
    harness.broker.add_history("AAPL", [100.0] * 60, day - timedelta(days=1))
    before = _signals(harness)
    harness.set_time(f"{day}T09:00:00")
    await atlas.until(lambda: len(_signals(harness)) > len(before), f"the run of {day}")
    await atlas.settle()


def _signals(harness: Harness) -> list[tuple[Any, ...]]:
    return harness.rows("audit", "SELECT signal, target_quantity, outcome, reason FROM strategy_signals ORDER BY id")


def _exits(harness: Harness) -> list[tuple[Any, ...]]:
    query = "SELECT side, quantity, exit_reason FROM strategy_trades WHERE symbol = 'AAPL' ORDER BY id"
    return harness.rows("live_state", query)


def test_closing_rule_closes_at_the_next_open_and_its_reason_is_saved(harness: Harness) -> None:
    strategy = _Strategy(LONG, reason="below its average")
    _add(harness, strategy)

    async def script(atlas: Atlas) -> None:
        await _enter(harness, atlas)
        await _next_morning(harness, atlas)
        (order,) = harness.broker.working_orders("AAPL")
        assert (order.order.orderType, order.order.action, order.order.tif) == ("MKT", "SELL", "OPG")
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAPL=97.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.stop()

    assert harness.run(script) == 0
    assert strategy.asked == [MONDAY]  # closing comes before a new signal
    assert _signals(harness)[1] == (None, 0.0, "submitted", "below its average")
    assert _exits(harness) == [("BUY", 10.0, None), ("SELL", 10.0, "below its average")]
    query = "SELECT order_type, exit_reason FROM order_audit ORDER BY order_id"
    assert harness.rows("audit", query) == [
        ("LMT", None),
        ("LMT", "take_profit"),
        ("STP", "stop_loss"),
        ("MKT", "below its average"),
    ]
    harness.assert_consistent()


def test_a_signal_of_zero_closes_nothing(harness: Harness) -> None:
    strategy = _Strategy(LONG, NOTHING)
    _add(harness, strategy)

    async def script(atlas: Atlas) -> None:
        await _enter(harness, atlas)
        await _next_morning(harness, atlas)
        assert atlas.held("trend", "AAPL") == 10
        assert [order.order.orderType for order in harness.broker.working_orders("AAPL")] == ["LMT", "STP"]
        await atlas.stop()

    assert harness.run(script) == 0
    assert strategy.asked == [MONDAY, TUESDAY]
    assert [outcome for _signal, _target, outcome, _reason in _signals(harness)] == ["submitted", "no_signal"]


@pytest.mark.parametrize(
    ("price", "expected"), [(89.0, [("SELL", 10.0, "stop_loss")]), (121.0, [("SELL", 10.0, "take_profit")])]
)
def test_a_stop_and_a_target_are_named(harness: Harness, price: float, expected: list[Any]) -> None:
    _add(harness, _Strategy(LONG))

    async def script(atlas: Atlas) -> None:
        await _enter(harness, atlas)
        harness.broker.trade("AAPL", price)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert _exits(harness)[1:] == expected


@pytest.mark.parametrize(
    ("wish", "expected"),
    [
        (signal(4, stop=90, goal=120), [("SELL", 6.0, "signal")]),
        (signal(0, stop=90, goal=120, side=1), [("SELL", 10.0, "signal")]),
        (signal(-5, stop=110, goal=80), [("SELL", 10.0, "reversal"), ("SELL", 5.0, None)]),
    ],
)
def test_smaller_and_reversed_positions_are_named(harness: Harness, wish: dict[str, Any], expected: list[Any]) -> None:
    _add(harness, _Strategy(LONG, wish))

    async def script(atlas: Atlas) -> None:
        await _enter(harness, atlas)
        await _next_morning(harness, atlas)
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAPL=100.0)
        await atlas.until(lambda: len(_exits(harness)) == 1 + len(expected), "the fills")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert _exits(harness)[1:] == expected
    harness.assert_consistent()


def test_the_kill_switch_is_named(harness: Harness) -> None:
    _add(harness, _Strategy(LONG))

    async def script(atlas: Atlas) -> None:
        await _enter(harness, atlas)
        atlas.kill_switch_event.set()
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the liquidation")

    harness.run(script)
    assert _exits(harness)[1:] == [("SELL", 10.0, "kill_switch")]


def test_a_restart_does_not_change_what_a_strategy_is_told(harness: Harness) -> None:
    """Two purchases, a restart, a partial sale. The shares bought first are sold first, before and after."""
    strategy = _Strategy(NOTHING)
    _add(harness, strategy)
    harness.set_time("2026-12-28T09:45:00")

    async def buy(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0)
        await atlas.want(10)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the first purchase")
        harness.broker.trade("AAPL", 110.0)
        await atlas.want(30, last=110.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 30, "the second purchase")
        await atlas.settle()
        await atlas.stop()

    async def sell_some(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.want(15, last=110.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 15, "the sale")
        await atlas.settle()
        harness.broker.close_market()
        await _next_morning(harness, atlas, TUESDAY)
        await _next_morning(harness, atlas, WEDNESDAY)
        await atlas.stop()

    assert harness.run(buy) == 0
    assert harness.run(sell_some) == 0
    assert [(view.side, view.quantity, view.sessions_held) for view in strategy.told] == [
        ("long", 15.0, 1),
        ("long", 15.0, 2),
    ]
    assert {view.avg_entry_price for view in strategy.told} == {110.0}


def test_the_age_of_an_old_position_is_known(harness: Harness) -> None:
    """The calendar usually read goes back 40 days."""
    strategy = _Strategy(NOTHING)
    _add(harness, strategy)
    harness.set_time("2025-09-15T09:45:00")

    async def buy(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0)
        await atlas.want(10)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the purchase")
        await atlas.settle()
        await atlas.stop()

    async def run(atlas: Atlas) -> None:
        await atlas.started()
        await _next_morning(harness, atlas, TUESDAY)
        await atlas.stop()

    assert harness.run(buy) == 0
    harness.set_time("2026-12-28T17:00:00")
    assert harness.run(run) == 0
    days = [date(2025, 9, 15) + timedelta(days=n) for n in range((TUESDAY - date(2025, 9, 15)).days)]
    assert strategy.told[0].sessions_held == sum(harness.broker.trades_on(day) for day in days)


def test_a_share_of_the_capital_becomes_whole_shares_and_is_not_resized(harness: Harness) -> None:
    """Capital of 10,000 at a last close of 100, half of it."""
    half = signal(1, stop=90, goal=120) | {"capital_share": 0.5}
    _add(harness, _Strategy(half), weight=0.1)

    async def script(atlas: Atlas) -> None:
        await _enter(harness, atlas, held=50)
        harness.broker.trade("AAPL", 115.0)  # half of the capital is now a different number of shares
        await _next_morning(harness, atlas)
        assert atlas.held("trend", "AAPL") == 50
        await atlas.stop()

    assert harness.run(script) == 0
    assert _signals(harness) == [(1, 50.0, "submitted", None), (1, 50.0, "no_delta", None)]


def test_a_share_that_buys_nothing_is_reported(harness: Harness) -> None:
    _add(harness, _Strategy(signal(1, stop=90, goal=120) | {"capital_share": 0.005}), weight=0.1)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: _signals(harness), "the run")
        await atlas.stop()

    assert harness.run(script) == 0
    assert _signals(harness) == [(1, 0.0, "skipped", "its share of the capital buys less than one share")]
    assert harness.broker.sent == []


@pytest.mark.parametrize(
    ("old", "new", "form_values", "message"),
    [
        ("unused: int = 1", "length: int", {}, "parameters of Scripted: length"),
        ("unused: int = 1", "unused: int = 2", {"parameters": {}}, "its parameters are not those that were tested"),
        ("return 1", "raise OSError('broken')", {}, "OSError: broken"),
        (
            "def min_warmup",
            "def extra_symbols(self):\n        return ['SPY']\n\n    @property\n    def min_warmup",
            {},
            "its code names other symbols",
        ),
        (
            "def min_warmup",
            "def extra_symbols(self):\n        return ['NOWHERE']\n\n    @property\n    def min_warmup",
            {"extra_symbols": ["NOWHERE"]},
            "No security definition has been found",
        ),
    ],
)
def test_a_strategy_that_cannot_run_as_tested_does_not_start(
    harness: Harness, caplog: pytest.LogCaptureFixture, old: str, new: str, form_values: dict[str, Any], message: str
) -> None:
    strategy = _Strategy(LONG)
    _add(harness, strategy)
    harness.change_code("trend", old, new, **form_values)
    harness.broker.unknown_symbols.add("NOWHERE")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert strategy.asked == []
    assert message in caplog.text
