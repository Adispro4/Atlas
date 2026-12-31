"""Entries that wait for a price level, through ``live.py`` (docs/specs/stop-entries/spec.md)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from src.execution.orders import position_changes
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness

MONDAY, TUESDAY, WEDNESDAY = date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)


class _Breakout:
    """Buys 10 (or *target*) once the price reaches 105, and remembers the last bar of each run."""

    def __init__(self, target: float = 10, **prices: float) -> None:
        self.target = target
        self.prices = {"stop": 95.0, "goal": 120.0, "level": 105.0} | prices
        self.days: list[date] = []

    def __call__(self, data: Any) -> dict[str, Any]:
        self.days.append(data.index[-1].date())
        return signal(self.target, **self.prices)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)


def _start(harness: Harness, plan: _Breakout, *, schedule: str = "daily") -> None:
    harness.add_strategy("trend", plan, schedule=schedule)
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)


def _sent(harness: Harness) -> list[tuple[Any, ...]]:
    """Type, action, level, limit and lifetime of every order that was sent."""
    prices = {"LMT": ("lmtPrice",), "STP": ("auxPrice",), "STP LMT": ("auxPrice", "lmtPrice")}
    return [
        (
            sim.order.orderType,
            sim.order.action,
            *(getattr(sim.order, name) for name in prices.get(sim.order.orderType, ())),
            sim.order.tif,
        )
        for sim in harness.broker.sent
    ]


ENTRY = [
    ("STP LMT", "BUY", 105.0, 107.1, "DAY"),
    ("LMT", "SELL", 120.0, "GTC"),
    ("STP", "SELL", 95.0, "GTC"),
]


def _entries(harness: Harness, database: str = "audit") -> list[tuple[Any, ...]]:
    query = "SELECT order_type, status, rejection_reason FROM order_audit WHERE COALESCE(parent_id, 0) = 0 ORDER BY id"
    return harness.rows(database, query)


async def _until_sent(harness: Harness, atlas: Atlas, count: int) -> None:
    await atlas.until(lambda: len(harness.broker.sent) == count, f"{count} orders, and not {_sent(harness)}")


def _next_morning(harness: Harness, day: date, *bars: tuple[date, float]) -> None:
    """End the session, add the closes of *bars*, and stand at 09:00 on *day*."""
    harness.broker.close_market()
    for last, close in bars:
        harness.broker.add_history("AAPL", [100.0] * 59 + [close], last)
    harness.set_time(f"{day}T09:00:00")


# ── A session ────────────────────────────────────────────────────────────────


def test_level_reached_during_the_day(harness: Harness) -> None:
    """E1. The order waits for its level, and the position then has a working stop-loss and target."""
    _start(harness, _Breakout())

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        assert _sent(harness) == ENTRY
        assert harness.rows("audit", "SELECT order_type, aux_price, limit_price FROM order_audit ORDER BY id") == [
            ("STP LMT", 105.0, 107.1),
            ("LMT", None, 120.0),
            ("STP", 95.0, None),
        ]
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0)
        harness.broker.trade("AAPL", 104.9)
        await atlas.settle()
        assert atlas.held("trend", "AAPL") == 0
        harness.broker.trade("AAPL", 105.2)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        harness.broker.trade("AAPL", 94.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the stop-loss")
        await atlas.settle()
        assert harness.broker.working_orders() == []
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


def test_short_sale_below_a_level(harness: Harness) -> None:
    _start(harness, _Breakout(-10, level=95.0, stop=105.0, goal=80.0))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        assert _sent(harness)[0] == ("STP LMT", "SELL", 95.0, 93.1, "DAY")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=99.0)
        harness.broker.trade("AAPL", 94.5)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == -10, "the entry")
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


@pytest.mark.parametrize("price", [None, 105.5])
def test_open_beyond_the_level(harness: Harness, price: float | None) -> None:
    """E2 and E3. Within the limit the entry fills at the open. Beyond it nothing fills, unless the price comes back."""
    _start(harness, _Breakout(**({} if price is None else {"price": price})))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=106.0)
        await atlas.settle()
        if price is not None:
            assert _sent(harness)[0] == ("STP LMT", "BUY", 105.0, 105.5, "DAY")
            assert atlas.held("trend", "AAPL") == 0
            harness.broker.trade("AAPL", 105.4)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("live_state", "SELECT fill_price FROM strategy_trades") == [
        (106.0 if price is None else 105.4,)
    ]
    harness.assert_consistent()


def test_entry_without_a_fill_ends_with_the_day_and_frees_its_money(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """E3. Not triggered is no failure, and the next day decides again."""
    plan = _Breakout()
    _start(harness, plan)
    caplog.set_level("INFO")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        gate = atlas.execution_manager._risk_gate  # type: ignore[union-attr]
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=110.0)
        harness.set_time("2026-12-29T16:00:00")
        harness.broker.close_market()
        await atlas.until(lambda: _entries(harness) == [("STP LMT", "CANCELLED", "not_triggered")], "the report")
        assert harness.broker.working_orders() == []
        assert atlas.execution_manager.working_orders() == []  # type: ignore[union-attr]
        assert gate is not None

        plan.prices["level"] = 112.0
        _next_morning(harness, WEDNESDAY, (TUESDAY, 110.0))
        await _until_sent(harness, atlas, 6)
        assert _sent(harness)[3] == ("STP LMT", "BUY", 112.0, 114.24, "DAY")
        await atlas.stop()

    assert harness.run(script) == 0
    assert "Not triggered: the entry of trend in AAPL at 105.0 has expired" in caplog.text
    assert plan.days == [MONDAY, TUESDAY]


def test_nothing_is_sent_while_the_position_is_held(harness: Harness) -> None:
    """E4. The strategy goes on asking for its breakout, and keeps its shares, stop-loss and target."""
    plan = _Breakout()
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=106.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        _next_morning(harness, WEDNESDAY, (TUESDAY, 108.0))
        await atlas.until(lambda: len(plan.days) == 2, "the second run")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert _sent(harness) == ENTRY
    harness.assert_consistent()


def test_reversal_closes_before_the_short_entry_waits(harness: Harness) -> None:
    """E9."""
    plan = _Breakout()
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=106.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")

        plan.target, plan.prices = -10, {"stop": 105.0, "goal": 80.0, "level": 95.0}
        _next_morning(harness, WEDNESDAY, (TUESDAY, 100.0))
        await _until_sent(harness, atlas, 4)
        assert _sent(harness)[3] == ("MKT", "SELL", "OPG")
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAPL=99.0)
        await _until_sent(harness, atlas, 7)
        assert _sent(harness)[4] == ("STP LMT", "SELL", 95.0, 93.1, "DAY")
        assert atlas.held("trend", "AAPL") == 0
        harness.broker.trade("AAPL", 94.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == -10, "the short entry")
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


# ── Without a price limit ────────────────────────────────────────────────────


def test_plain_stop_that_costs_more_than_was_set_aside(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    """E10. With the setting off, the order buys at any price beyond its level."""
    harness.config["risk"]["entry_stop_limit_pct"] = None
    _start(harness, _Breakout(goal=150.0))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        assert _sent(harness)[0] == ("STP", "BUY", 105.0, "DAY")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=115.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.stop()

    assert harness.run(script) == 0
    assert "level 105.0, set aside 110.250, 4.750 more a share" in caplog.text
    harness.assert_consistent()


@pytest.mark.parametrize(
    ("switched_off", "prices", "reason"),
    [
        (False, {"price": 110.0}, "price_cap_exceeded"),
        (True, {"price": 110.0}, None),
        (False, {"goal": 107.0}, "invalid_bracket_prices"),  # below the limit of 107.1
        (True, {"goal": 107.0}, None),
        (True, {"stop": 105.0}, "invalid_bracket_prices"),
    ],
)
def test_what_is_refused(harness: Harness, switched_off: bool, prices: dict[str, float], reason: str | None) -> None:
    if switched_off:
        harness.config["risk"]["entry_stop_limit_pct"] = None
    harness.allow_orders()

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        result = await atlas.want(10, **({"level": 105.0, "stop": 95.0} | prices))  # type: ignore[arg-type]
        assert reason in (result.rejection_reason or "") if reason else result.status == "submitted", result
        await atlas.stop()

    assert harness.run(script) == 0
    assert bool(harness.broker.sent) is (reason is None)


def test_waiting_entries_count_with_what_they_can_cost(harness: Harness) -> None:
    """R7. Two entries of 120 shares fit into 25.4% of the equity at 105, but not at their limit of 107.10."""
    harness.config["risk"] |= {
        "concentration_limit_pct": 25.4,
        "per_strategy_max_notional": 12_900,
        "per_strategy_max_contracts": 1_000,
    }
    harness.allow_orders(weight=0.5)
    harness.allow_orders("other", weight=0.5)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        prices = {"level": 105.0, "stop": 95.0}
        await atlas.want(130, **prices)  # type: ignore[arg-type]
        assert harness.broker.sent[0].quantity == 120, "as many as 12,900 can pay"
        refused = await atlas.want(120, strategy="other", **prices)  # type: ignore[arg-type]
        assert refused.gate_result is not None
        assert refused.gate_result.gate_number == 6, refused
        assert (await atlas.want(117, strategy="other", **prices)).status == "submitted"  # type: ignore[arg-type]
        await atlas.stop()

    assert harness.run(script) == 0


# ── Interruptions ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("fills_while_down", [False, True])
def test_restart_with_a_waiting_entry(harness: Harness, fills_while_down: bool) -> None:
    """E5. The entry is not taken for a stop-loss, is not sent twice, and its fill is found."""
    harness.config["shutdown"]["leave_orders_on_exchange"] = True
    _start(harness, _Breakout())

    async def first(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0)
        await atlas.settle()
        harness.crash()

    async def second(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        assert atlas.held("trend", "AAPL") == (10 if fills_while_down else 0)
        harness.broker.trade("AAPL", 106.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.stop()

    assert harness.run(first) == -1
    if fills_while_down:
        harness.broker.trade("AAPL", 105.5)
    assert harness.run(second) == 0
    assert _sent(harness) == ENTRY
    assert harness.rows("live_state", "SELECT quantity FROM strategy_trades") == [(10,)]
    harness.assert_consistent()


def test_kill_switch_cancels_a_waiting_entry(harness: Harness) -> None:
    _start(harness, _Breakout())

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0)
        atlas.kill_switch_event.set()
        await atlas.until(lambda: not harness.broker.working_orders(), "the cancel")

    harness.run(script)
    harness.broker.trade("AAPL", 106.0)
    assert harness.broker.position("AAPL") == 0
    assert _sent(harness) == ENTRY


def test_daily_halt_cancels_a_waiting_entry_and_keeps_the_stop_loss(harness: Harness) -> None:
    harness.config["risk"]["daily_loss_limit"] = 500
    harness.allow_orders()
    harness.set_time("2026-12-29T10:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: atlas.daily_breaker.state, "the first equity check")  # type: ignore[union-attr]
        harness.broker.open_market(AAPL=100.0, MSFT=100.0)
        await atlas.want(100)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "a position")
        assert (await atlas.want(10, "MSFT", level=105.0, stop=95.0)).status == "submitted"
        harness.broker.trade("AAPL", 92.0)
        await atlas.until(lambda: not harness.broker.working_orders("MSFT"), "the cancel of the entry")
        assert sorted(sim.order.orderType for sim in harness.broker.working_orders()) == ["LMT", "STP"]
        await atlas.stop()

    assert harness.run(script) == 0
    assert _entries(harness)[1][2] != "not_triggered", "a cancel during the day is not an untriggered entry"


# ── Weekly strategies ────────────────────────────────────────────────────────


def test_weekly_entry_is_sent_every_day_until_it_fills(harness: Harness) -> None:
    """E6. Monday's decision, on Friday's close. It fills on Wednesday, stops out, and is not sent on Thursday."""
    friday = date(2026, 12, 4)
    plan = _Breakout()
    harness.add_strategy("trend", plan, schedule="weekly")
    harness.broker.add_history("AAPL", [100.0] * 60, friday)
    harness.set_time("2026-12-07T09:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3)
        for number, last in enumerate([date(2026, 12, 7), date(2026, 12, 8)], start=2):
            harness.broker.open_market(AAPL=101.0)
            _next_morning(harness, date(2026, 12, last.day + 1), (last, 102.0))
            await _until_sent(harness, atlas, 3 * number)
        assert _sent(harness) == ENTRY * 3
        assert plan.days == [friday] * 3, "the same bars each time"
        harness.broker.open_market(AAPL=103.0)
        harness.broker.trade("AAPL", 105.5)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        harness.broker.trade("AAPL", 94.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the stop-loss")
        _next_morning(harness, date(2026, 12, 10), (date(2026, 12, 9), 94.0))
        await atlas.settle(0.6)
        assert len(plan.days) == 3
        _next_morning(harness, date(2026, 12, 14), (date(2026, 12, 11), 94.0))
        await _until_sent(harness, atlas, 12)
        assert plan.days[3:] == [date(2026, 12, 11)], "a new week, a new decision"
        await atlas.stop()

    assert harness.run(script, timeout=40) == 0


def test_an_entry_that_is_sent_again_keeps_its_turn(harness: Harness) -> None:
    """The weekly strategy stands first in the configuration, so its order goes first on Tuesday too."""
    harness.add_strategy("slow", _Breakout(10), schedule="weekly", weight=0.5)
    harness.add_strategy("quick", _Breakout(7), weight=0.5)
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 4))
    harness.set_time("2026-12-07T09:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 6)
        harness.broker.open_market(AAPL=101.0)
        _next_morning(harness, date(2026, 12, 8), (date(2026, 12, 7), 102.0))
        await _until_sent(harness, atlas, 12)
        entries = [sim.order.totalQuantity for sim in harness.broker.sent if sim.order.orderType == "STP LMT"]
        assert entries == [10, 7, 10, 7]
        await atlas.stop()

    assert harness.run(script) == 0


def test_restart_on_tuesday_sends_the_weekly_entry_once(harness: Harness) -> None:
    friday = date(2026, 12, 4)
    plan = _Breakout()
    harness.add_strategy("trend", plan, schedule="weekly")
    harness.broker.add_history("AAPL", [100.0] * 60, friday)
    harness.set_time("2026-12-07T09:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 3 * expected)
        await atlas.settle()
        assert len(harness.broker.sent) == 3 * expected
        await atlas.stop()

    expected = 1
    assert harness.run(script) == 0
    expected = 2
    _next_morning(harness, date(2026, 12, 8), (date(2026, 12, 7), 101.0))
    assert harness.run(script) == 0
    assert plan.days == [friday, friday]


# ── Universe strategies ──────────────────────────────────────────────────────


def test_universe_entry_waits_for_its_level(harness: Harness) -> None:
    """E7. Its size and its money are those of the limit, 107.10, and not of the last close."""
    harness.config["risk"] |= {
        "per_strategy_max_contracts": 5_000,
        "per_strategy_max_notional": 100_000,
        "max_position_size": 100_000,
        "concentration_limit_pct": 100.0,
    }

    def plan(_data: Any) -> dict[str, Any]:
        return {
            "positions": {"AAA": 0.5, "BBB": 0.4},
            "confidence": 1.0,
            "metadata": {},
            "entry_stop_prices": {"AAA": 105.0},
        }

    harness.add_universe_strategy("momentum", ["AAA", "BBB"], plan)
    for symbol in ("AAA", "BBB"):
        harness.broker.add_history(symbol, [100.0] * 60, MONDAY)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await _until_sent(harness, atlas, 2)
        orders = {sim.symbol: (sim.order.orderType, sim.quantity) for sim in harness.broker.sent}
        assert orders == {"AAA": ("STP LMT", 466), "BBB": ("LMT", 400)}
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAA=100.0, BBB=100.0)
        await atlas.until(lambda: atlas.held("momentum", "BBB") == 400, "the plain entry")
        assert atlas.held("momentum", "AAA") == 0
        harness.broker.trade("AAA", 105.5)
        await atlas.until(lambda: atlas.held("momentum", "AAA") == 466, "the entry at its level")
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


# ── Dry run ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("bar", "price"),
    [
        ((101.0, 106.0, 100.0, 104.0), 105.021),  # the level and 2 basis points
        ((106.0, 108.0, 100.0, 104.0), 106.0212),
        ((110.0, 112.0, 108.0, 111.0), None),
        ((101.0, 104.0, 100.0, 103.0), None),
    ],
)
def test_dry_run_waits_for_the_bar_of_the_day(
    harness: Harness, bar: tuple[float, float, float, float], price: float | None
) -> None:
    """E8. Nothing is sent, and the next morning decides by that day's bar whether the entry filled."""
    harness.config["ibkr"]["trading_mode"] = "dry_run"
    harness.config["storage"] |= {"live_state_db": "./data/dry_state.sqlite", "audit_db": "./data/dry_audit.sqlite"}
    plan = _Breakout()
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: plan.days, "the first run")
        await atlas.settle()
        assert _entries(harness, "dry_audit") == [("STP LMT", "DRY_RUN_WAITING", None)]
        harness.set_time("2026-12-29T16:30:00")
        await atlas.settle()
        assert atlas.held("trend", "AAPL") == 0
        harness.broker.add_history("AAPL", [100.0] * 59 + [bar[3]], TUESDAY)
        harness.broker.set_bar("AAPL", TUESDAY, *bar)
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(plan.days) == 2, "the second run")
        await atlas.settle()
        assert atlas.held("trend", "AAPL") == (10 if price else 0)
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.broker.sent == []
    trades = harness.rows("dry_state", "SELECT fill_price FROM strategy_trades")
    if price is None:
        assert trades == []
        assert _entries(harness, "dry_audit")[0] == ("STP LMT", "DRY_RUN_EXPIRED", "not_triggered")
        assert len(_entries(harness, "dry_audit")) == 2, "the second morning asks again"
    else:
        assert trades == [(pytest.approx(price),)]
        assert _entries(harness, "dry_audit") == [("STP LMT", "DRY_RUN_FILLED", None)]


def test_dry_run_of_a_universe_settles_before_it_rebalances(harness: Harness) -> None:
    """The second morning sees the shares that the entry of the first day bought, and buys them once."""
    harness.config["ibkr"]["trading_mode"] = "dry_run"
    harness.config["storage"] |= {"live_state_db": "./data/dry_state.sqlite", "audit_db": "./data/dry_audit.sqlite"}
    harness.config["risk"] |= {
        "per_strategy_max_contracts": 5_000,
        "per_strategy_max_notional": 100_000,
        "max_position_size": 100_000,
        "concentration_limit_pct": 100.0,
    }
    days: list[date] = []

    def plan(data: Any) -> dict[str, Any]:
        days.append(data["AAA"].index[-1].date())
        weights, levels = {"AAA": 0.5}, {"AAA": 105.0}
        return {"positions": weights, "confidence": 1.0, "metadata": {}, "entry_stop_prices": levels}

    harness.add_universe_strategy("momentum", ["AAA"], plan)
    harness.broker.add_history("AAA", [100.0] * 60, MONDAY)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: days, "the first run")
        await atlas.settle()
        assert atlas.held("momentum", "AAA") == 0
        harness.set_time("2026-12-29T16:30:00")
        harness.broker.add_history("AAA", [100.0] * 59 + [106.0], TUESDAY)
        harness.broker.set_bar("AAA", TUESDAY, 101.0, 107.0, 100.0, 106.0)
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(days) == 2, "the second run")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("dry_state", "SELECT side, quantity FROM strategy_trades") == [("BUY", 466.0)]
    # The capital has grown by 457 dollars, half of which and what the limit had set aside buy 7 shares more.
    assert harness.rows("dry_audit", "SELECT quantity, status FROM order_audit ORDER BY id") == [
        (466.0, "DRY_RUN_FILLED"),
        (7.0, "DRY_RUN_WAITING"),
    ]
