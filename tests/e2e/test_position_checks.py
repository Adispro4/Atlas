"""Positions are compared with IBKR at a start, after a reconnection and while running, all in the same way (R91)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import live
import pytest

from src.core.config import load_and_validate_config
from src.execution.positions.position_monitor import PositionMonitor
from tests.e2e.operator_api import running_api


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness
    from tests.e2e.operator_api import Api


@pytest.fixture(autouse=True)
def _checks_often(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    made = PositionMonitor.__init__

    def make(self: PositionMonitor, **parts: Any) -> None:
        made(self, **parts)
        self._interval = 0.2  # type: ignore[assignment]

    monkeypatch.setattr(PositionMonitor, "__init__", make)
    harness.set_time("2026-12-29T10:30:00")
    harness.allow_orders()


async def _long_100(harness: Harness, atlas: Atlas) -> Api:
    """100 AAPL bought at 100, with a stop at 90 and a target at 120."""
    api = await running_api(atlas, harness)
    harness.broker.open_market(AAPL=100.0, MSFT=50.0)
    assert (await atlas.want(100)).status == "submitted"
    await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
    await atlas.settle()
    return api


def _orders(harness: Harness) -> list[tuple[str, float]]:
    return sorted((sim.order.orderType, sim.remaining) for sim in harness.broker.working_orders())


def _outside_trades(harness: Harness) -> list[tuple[Any, ...]]:
    return harness.rows(
        "live_state",
        "SELECT strategy_name, symbol, side, quantity, fill_price, realized_pnl_delta, price_unknown "
        "FROM strategy_trades WHERE exit_reason = 'outside'",
    )


def test_a_sale_in_tws_is_booked_and_pauses_the_strategy(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        api = await _long_100(harness, atlas)
        assert (await api.state()).last_difference is None
        harness.broker.trade_outside("AAPL", -40, 105.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 60, "the check")
        await atlas.until(lambda: _orders(harness) == [("LMT", 60), ("STP", 60)], "the stop for what is left")
        status = await api.strategy()
        assert (status.state, status.reason) == (
            "paused",
            "its position differed from IBKR: Atlas had 100 AAPL, IBKR has 60",
        )
        assert (await atlas.want(100)).rejection_reason == "the strategy is paused"
        check = (await api.state()).last_difference
        assert check is not None
        assert (check.occasion, check.result) == ("running", "taken over")
        (found,) = check.differences
        assert (found.symbol, found.atlas, found.broker, found.shares) == ("AAPL", "100", "60", {"trend": "-40"})
        assert (found.paused, found.price, found.price_known) == (["trend"], "105", True)

        await api.do("resume")
        await atlas.settle(1)
        assert (await api.strategy()).state == "active", "the same execution is not booked again"
        last = (await api.state()).last_check
        assert last is not None
        assert last.result == "agreed"
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()
    assert _outside_trades(harness) == [("trend", "AAPL", "SELL", 40, 105, 200, 0)]
    ((reason, severity),) = harness.rows(
        "live_state", "SELECT reason, severity FROM risk_events WHERE event_type = 'position_difference'"
    )
    assert reason.startswith("The position in AAPL differs: Atlas had 100, IBKR has 60.")
    assert severity == "CRITICAL"


def test_a_position_without_a_strategy_can_be_closed(harness: Harness) -> None:
    """It counts with what it cost, gets no orders, and pauses nobody who does not trade its symbol."""

    async def script(atlas: Atlas) -> None:
        api = await _long_100(harness, atlas)
        harness.broker.trade_outside("MSFT", 30, 50.0)
        await atlas.until(lambda: atlas.held("orphan", "MSFT") == 30, "the check")
        await atlas.settle()
        assert _orders(harness) == [("LMT", 100), ("STP", 100)]
        assert (await api.strategy()).state == "active"
        orphan = await api.strategy("orphan")
        assert (orphan.state, orphan.running) == ("no_strategy", False)
        assert [(held.symbol, held.quantity, held.avg_entry_price) for held in orphan.positions] == [
            ("MSFT", "30", "50.0")
        ]

        half = await api.ask("POST", "/api/strategy/orphan/reduce/MSFT", quantity=10.0)
        assert half.json()["status"] == "submitted", half.text
        await atlas.until(lambda: atlas.held("orphan", "MSFT") == 20, "the reduction")
        await atlas.settle()
        rest = await api.ask("POST", "/api/strategy/orphan/flatten/MSFT")
        assert rest.json()["status"] == "submitted", rest.text
        await atlas.until(lambda: atlas.held("orphan", "MSFT") == 0, "the closing")
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()
    assert _outside_trades(harness) == [("orphan", "MSFT", "BUY", 30, 50, 0, 0)]


def test_what_happened_while_atlas_was_off_waits_for_its_price(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """IBKR reports executions of the day only. The operator enters the price, here while Atlas does not run."""

    async def first(atlas: Atlas) -> None:
        await _long_100(harness, atlas)
        await atlas.stop()

    async def second(atlas: Atlas) -> None:
        api = await running_api(atlas, harness)
        status = await api.strategy()
        assert (status.state, status.positions) == ("paused", [])
        check = (await api.state()).last_difference
        assert check is not None
        assert (check.occasion, check.differences[0].price_known) == ("start", False)
        await atlas.stop()

    assert harness.run(first) == 0
    for order in harness.broker.working_orders():
        harness.broker.cancel_as_broker(order.order_id)
    harness.broker.trade_outside("AAPL", -100, 90.0, reported=False)
    assert harness.run(second) == 0
    harness.assert_consistent()
    ((*_, estimated_loss, unknown),) = _outside_trades(harness)
    assert (estimated_loss, unknown) == (0, 1)

    config = load_and_validate_config(harness.folder / "config.yaml")
    capsys.readouterr()
    assert live._trade_prices(config, None, None) == 0
    assert "trade 2: trend, SELL 100 AAPL" in capsys.readouterr().out
    assert live._trade_prices(config, 1, Decimal(90)) == 1, "the price of the entry is known"
    assert live._trade_prices(config, 2, Decimal(90)) == 0
    assert live._trade_prices(config, None, None) == 0
    assert "The price of every trade is known." in capsys.readouterr().out
    assert _outside_trades(harness) == [("trend", "AAPL", "SELL", 100, 90, -1000, 0)]
    ((realized,),) = harness.rows("live_state", "SELECT realized_pnl FROM strategy_positions")
    assert realized == -1000


def test_shares_from_a_split_cost_nothing(harness: Harness) -> None:
    """The price is entered while Atlas runs, and counts at once and after a restart."""

    async def script(atlas: Atlas) -> None:
        api = await _long_100(harness, atlas)
        harness.broker.trade_outside("AAPL", 100, 50.0, reported=False)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 200, "the check")
        refused = await api.ask("POST", "/api/trades/1/price", price="0")
        assert refused.status_code == 409
        assert (await api.ask("POST", "/api/trades/2/price", price="-1")).status_code == 422
        answer = await api.ask("POST", "/api/trades/2/price", price="0")
        assert answer.status_code == 200, answer.text
        (held,) = (await api.strategy()).positions
        assert (held.quantity, held.avg_entry_price) == ("200", "50.0")
        await atlas.stop()

    async def again(atlas: Atlas) -> None:
        (held,) = (await (await running_api(atlas, harness)).strategy()).positions
        assert (held.quantity, held.avg_entry_price) == ("200", "50.0")
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.run(again) == 0
    harness.assert_consistent()


def test_positions_are_compared_right_after_a_reconnection(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.config["monitoring"] = {"position_monitor_enabled": False}  # so that only the reconnection can find it

    async def script(atlas: Atlas) -> None:
        api = await _long_100(harness, atlas)
        harness.broker.trade_outside("AAPL", -100, 95.0)
        await atlas.settle(1)
        assert atlas.held("trend", "AAPL") == 100
        harness.broker.drop_connection()
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the check")
        await atlas.until(lambda: not harness.broker.working_orders(), "its stop and target to be cancelled")
        assert (await api.strategy()).state == "paused"
        check = (await api.state()).last_difference
        assert check is not None
        assert check.occasion == "reconnection"
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


def test_atlas_keeps_its_figure_if_the_policy_says_so(harness: Harness) -> None:
    harness.config["risk"]["reconciliation_policy"] = "halt_and_alert"

    async def script(atlas: Atlas) -> None:
        api = await _long_100(harness, atlas)
        harness.broker.trade_outside("AAPL", -40, 105.0)

        await atlas.until(lambda: harness.rows("live_state", "SELECT 1 FROM risk_events"), "the check")
        await atlas.settle(1)
        assert atlas.held("trend", "AAPL") == 100
        assert (await api.strategy()).state == "paused"
        check = (await api.state()).last_check
        assert check is not None
        assert check.result == "not settled"
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("live_state", "SELECT COUNT(*) FROM risk_events WHERE event_type = 'position_difference'") == [
        (1,)
    ]
    assert _outside_trades(harness) == []


@pytest.mark.parametrize("policy", ["auto_adopt", "halt_and_alert"])
def test_a_conversion_made_in_tws_is_no_position(harness: Harness, policy: str) -> None:
    """TWS lists converted money among the positions, as so many "shares" of GBP in USD."""
    harness.config["risk"]["reconciliation_policy"] = policy
    harness.broker.converted["GBP"] = -10_000.0

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.converted["GBP"] = -20_000.0  # another one while Atlas runs
        await asyncio.sleep(1)
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.broker.sent == []
    assert harness.rows("live_state", "SELECT symbol, quantity FROM strategy_positions") == []
    assert harness.rows("live_state", "SELECT symbol FROM strategy_trades") == []
