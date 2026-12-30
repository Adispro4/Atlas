"""E1, E5 and E13: daily and weekly strategies, from the last close to the opening auction."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from src.data.historical.accepted_jumps import accept_jump
from src.execution.orders import position_changes
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness
    from tests.e2e.sim_broker import SimOrder


MONDAY = date(2026, 12, 28)


class _Plan:
    """A strategy that wants *target*, and remembers the bars it saw."""

    def __init__(self, target: float, **prices: float) -> None:
        self.target = target
        self.prices = {"stop": 90.0, "goal": 120.0} | prices
        self.days: list[date] = []

    def __call__(self, data: Any) -> dict[str, Any]:
        self.days.append(data.index[-1].date())
        return signal(self.target, **self.prices)  # type: ignore[arg-type]


def _start(harness: Harness, plan: _Plan, *, schedule: str = "daily") -> None:
    harness.add_strategy("trend", plan, schedule=schedule)
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)


def _sent(harness: Harness) -> list[tuple[str, str, float, str]]:
    return [_describe(order) for order in harness.broker.sent]


def _describe(sim: SimOrder) -> tuple[str, str, float, str]:
    order = sim.order
    price = {"LMT": order.lmtPrice, "STP": order.auxPrice}.get(order.orderType, 0.0)
    return order.orderType, order.action, price, order.tif


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)


# ── Entries ──────────────────────────────────────────────────────────────────


def test_a_whole_trade(harness: Harness) -> None:
    """E1: last close, signal, order for the open, fill, target, shutdown."""
    plan = _Plan(10)
    _start(harness, plan)
    harness.set_time("2026-12-29T08:55:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        assert plan.days == []
        harness.set_time("2026-12-29T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the orders")
        assert _sent(harness) == [
            ("LMT", "BUY", 102.0, "OPG"),
            ("LMT", "SELL", 120.0, "GTC"),
            ("STP", "SELL", 90.0, "GTC"),
        ]
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        harness.broker.trade("AAPL", 121.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the target")
        await atlas.settle()
        assert await atlas.equity() == pytest.approx(100_000 + 10 * (121 - 101) - 2)
        await atlas.stop()

    assert harness.run(script) == 0
    assert plan.days == [MONDAY]
    assert harness.broker.working_orders() == []
    harness.assert_consistent()


@pytest.mark.parametrize(
    ("target", "price", "expected"),
    [
        (10, 97.5, ("LMT", "BUY", 97.5, "DAY")),
        (10, 101.0, ("LMT", "BUY", 101.0, "DAY")),
        (10, 103.0, None),  # over 2% worse than the last close
        (-10, None, ("LMT", "SELL", 98.0, "OPG")),
        (-10, 104.0, ("LMT", "SELL", 104.0, "DAY")),
        (-10, 97.0, None),
    ],
)
def test_entry_price(harness: Harness, target: int, price: float | None, expected: tuple[Any, ...] | None) -> None:
    prices = {"stop": 90.0, "goal": 120.0} if target > 0 else {"stop": 110.0, "goal": 80.0}
    plan = _Plan(target, **prices, **({} if price is None else {"price": price}))
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: plan.days, "the run")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert (_sent(harness) or [None])[0] == expected


@pytest.mark.parametrize("price", [None, 95.0])
def test_entry_that_misses_lapses_and_the_strategy_decides_again(harness: Harness, price: float | None) -> None:
    """E5: no fill on day one, the same decision on day two, another on day three."""
    plan = _Plan(10, **({} if price is None else {"price": price}))
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the first orders")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=105.0)
        harness.set_time("2026-12-29T16:00:00")
        harness.broker.close_market()
        await atlas.settle()
        assert harness.broker.working_orders() == []

        harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 29))
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 6, "the second orders")
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAPL=94.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        harness.broker.close_market()
        await atlas.settle()

        plan.target = 4
        harness.broker.add_history("AAPL", [94.0] * 60, date(2026, 12, 30))
        harness.set_time("2026-12-31T09:00:00")
        await atlas.until(lambda: _sent(harness)[6:] == [("MKT", "SELL", 0.0, "OPG")], "the exit order")
        harness.set_time("2026-12-31T09:30:00")
        harness.broker.open_market(AAPL=96.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 4, "the exit")
        await atlas.until(lambda: len(harness.broker.working_orders()) == 2, "the new stop and target")
        await atlas.stop()

    assert harness.run(script) == 0
    assert plan.days == [MONDAY, date(2026, 12, 29), date(2026, 12, 30)]
    harness.assert_consistent()


@pytest.mark.parametrize("accepted", [False, True])
def test_no_trade_on_the_close_of_a_jump_unless_it_is_marked_as_real(harness: Harness, accepted: bool) -> None:
    """The position stays, with its stop-loss and target, and the next good day counts again."""
    plan = _Plan(10, stop=50.0, goal=200.0)
    _start(harness, plan)
    if accepted:
        accept_jump(harness.folder / "research/strategy_registry.sqlite", "AAPL", date(2026, 12, 29))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the entry orders")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        harness.broker.close_market()
        await atlas.settle()

        plan.target = 20
        harness.broker.add_history("AAPL", [*[100.0] * 59, 140.0], date(2026, 12, 29))
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(harness.rows("audit", "SELECT 1 FROM strategy_signals")) == 2, "the second run")
        await atlas.settle()
        assert len(harness.broker.sent) == (6 if accepted else 3)
        assert len(harness.broker.working_orders()) == (5 if accepted else 2)

        harness.broker.add_history("AAPL", [*[100.0] * 58, 140.0, 140.0], date(2026, 12, 30))
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAPL=140.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == (20 if accepted else 10), "the open")
        harness.broker.close_market()
        await atlas.settle()
        harness.set_time("2026-12-31T09:00:00")
        await atlas.until(lambda: len(harness.rows("audit", "SELECT 1 FROM strategy_signals")) == 3, "the third run")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    outcomes = harness.rows("audit", "SELECT outcome, reason FROM strategy_signals ORDER BY id")
    expected = ["submitted", "submitted", "no_delta"] if accepted else ["submitted", "missed", "submitted"]
    assert [outcome for outcome, _reason in outcomes] == expected
    assert accepted or "AAPL moved by +41% on 2026-12-29" in outcomes[1][1]
    harness.assert_consistent()


# ── Exits ────────────────────────────────────────────────────────────────────


async def _buy_on_monday(harness: Harness, atlas: Atlas) -> None:
    """Hold 10 AAPL from Monday, and stand at 09:05 on Tuesday."""
    await atlas.started()
    harness.broker.open_market(AAPL=100.0)
    await atlas.want(10)
    await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
    await atlas.settle()
    harness.broker.close_market()
    harness.broker.sent.clear()
    harness.set_time("2026-12-29T09:05:00")


@pytest.mark.parametrize(("target", "opens_at"), [(0, 70.0), (0, 130.0), (-5, 96.0)])
def test_exit_in_the_opening_auction(harness: Harness, target: int, opens_at: float) -> None:
    """A gap beyond the stop does not matter: the exit is a market order. A reversal follows after it."""
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}
    harness.set_time("2026-12-28T10:00:00")

    async def script(atlas: Atlas) -> None:
        await _buy_on_monday(harness, atlas)
        assert (await atlas.want(target, stop=110.0, goal=80.0)).status == "submitted"
        await atlas.settle()
        assert _sent(harness) == [("MKT", "SELL", 0.0, "OPG")]
        assert (await atlas.want(target, stop=110.0, goal=80.0)).rejection_reason == "position_change_in_progress"
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=opens_at)
        await atlas.until(lambda: atlas.held("trend", "AAPL") <= 0, "the exit")
        if target:
            # The low limit is 2% below the last close, because the reversal was decided on that.
            await atlas.until(lambda: len(harness.broker.sent) == 4, "the short entry")
            assert _sent(harness)[1] == ("LMT", "SELL", 98.0, "DAY")
            harness.broker.trade("AAPL", 98.5)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == target, "the target position")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()
    assert len(harness.broker.working_orders()) == (2 if target else 0)


@pytest.mark.parametrize("fault", ["auction_cancels", "auction_ignores"])
def test_exit_that_misses_the_auction_becomes_a_normal_exit(harness: Harness, fault: str) -> None:
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}
    harness.set_time("2026-12-28T10:00:00")

    async def script(atlas: Atlas) -> None:
        await _buy_on_monday(harness, atlas)
        await atlas.want(0)
        setattr(harness.broker.faults, fault, True)
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=95.0)
        await atlas.settle()
        if fault == "auction_ignores":
            assert len(harness.broker.sent) == 1
            harness.set_time("2026-12-29T09:35:00")
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.stop()

    assert harness.run(script) == 0
    assert _sent(harness)[1] == ("LMT", "SELL", 94.05, "DAY")
    harness.assert_consistent()


def test_shutdown_before_the_open_takes_the_exit_back(harness: Harness) -> None:
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}
    harness.set_time("2026-12-28T10:00:00")

    async def script(atlas: Atlas) -> None:
        await _buy_on_monday(harness, atlas)
        await atlas.want(0)
        await atlas.stop()

    assert harness.run(script) == 0
    assert sorted(_describe(order)[0] for order in harness.broker.working_orders()) == ["LMT", "STP"]
    harness.assert_consistent()


def test_nothing_is_sent_in_the_last_minutes_before_the_open(harness: Harness) -> None:
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}
    harness.set_time("2026-12-29T09:26:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        assert (await atlas.want(10)).rejection_reason == "too_close_to_the_open"
        await atlas.stop()

    assert harness.run(script) == 0


# ── Schedule ─────────────────────────────────────────────────────────────────


def test_second_start_repeats_nothing(harness: Harness) -> None:
    plan = _Plan(10)
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        before = len(plan.days)
        await atlas.started()
        await atlas.until(lambda: len(plan.days) > before, "the run")
        await atlas.settle()
        await atlas.stop()

    harness.config["shutdown"]["leave_orders_on_exchange"] = True
    assert harness.run(script) == 0
    assert harness.run(script) == 0
    assert len(harness.broker.sent) == 3


@pytest.mark.parametrize(
    ("starts", "missed"),
    [("2026-12-29T09:20:00", True), ("2026-12-29T09:30:00", True), ("2026-12-25T09:05:00", False)],
)
def test_no_run_after_the_deadline_or_on_a_holiday(
    harness: Harness, caplog: pytest.LogCaptureFixture, starts: str, missed: bool
) -> None:
    plan = _Plan(10)
    _start(harness, plan)
    harness.broker.holidays.add(date(2026, 12, 25))
    harness.set_time(starts)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(0.5)
        await atlas.stop()

    assert harness.run(script) == 0
    assert plan.days == []
    assert ("was missed" in caplog.text) is missed


@pytest.mark.parametrize("arrives", [True, False])
def test_late_bar(harness: Harness, caplog: pytest.LogCaptureFixture, arrives: bool) -> None:
    plan = _Plan(10)
    harness.add_strategy("trend", plan)
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 24))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(0.5)
        assert plan.days == []
        if arrives:
            harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)
            await atlas.until(lambda: len(harness.broker.sent) == 3, "the orders")
        else:
            harness.set_time("2026-12-29T09:15:00")
            await atlas.until(lambda: "sends no order" in caplog.text, "the failure report")
        await atlas.stop()

    assert harness.run(script) == 0
    assert plan.days == ([MONDAY] if arrives else [])


def test_weekly_strategy_runs_on_tuesday_after_a_monday_holiday_and_through_a_clock_change(harness: Harness) -> None:
    """Labor Day is a Monday. New York leaves summer time on Sunday 1 November."""
    plan = _Plan(0)
    harness.add_strategy("trend", plan, schedule="weekly")
    harness.broker.holidays.add(date(2026, 9, 7))
    runs: list[tuple[str, int]] = []

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        for day, last_session in [
            ("2026-09-07", "2026-09-04"),
            ("2026-09-08", "2026-09-04"),
            ("2026-09-09", "2026-09-08"),
            ("2026-10-30", "2026-10-29"),
            ("2026-11-02", "2026-10-30"),
        ]:
            harness.broker.add_history("AAPL", [100.0] * 60, date.fromisoformat(last_session))
            for time in ("08:59:50", "09:00:00"):
                harness.set_time(f"{day}T{time}")
                await atlas.settle(0.4)
                runs.append((f"{day} {time}", len(plan.days)))
        await atlas.stop()

    harness.set_time("2026-09-07T08:00:00")
    assert harness.run(script, timeout=40) == 0
    assert [count for _when, count in runs] == [0, 0, 0, 1, 1, 1, 1, 1, 1, 2], runs
    assert plan.days == [date(2026, 9, 4), date(2026, 10, 30)]
