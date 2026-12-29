"""E4, E5 and E12: opening, reducing, closing and reversing, whatever happens on the way."""

from __future__ import annotations

import argparse
import logging
from typing import TYPE_CHECKING

import live
import pytest

from src.core.config import load_and_validate_config
from src.execution.orders import position_changes


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.e2e.harness import Atlas, Harness
    from tests.e2e.sim_broker import SimOrder

type Script = Callable[[Atlas], Awaitable[None]]


@pytest.fixture(autouse=True)
def _short_waits(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)
    harness.set_time("2026-12-29T10:30:00")
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}


def _orders(harness: Harness) -> list[tuple[str, str, float, float]]:
    """Working orders as (type, action, quantity, price)."""
    return sorted(_describe(order) for order in harness.broker.working_orders())


def _describe(sim: SimOrder) -> tuple[str, str, float, float]:
    order = sim.order
    return order.orderType, order.action, sim.remaining, order.auxPrice if order.orderType == "STP" else order.lmtPrice


def _long_100(harness: Harness, then: Script) -> int:
    """Run *then* with 100 AAPL bought at 100, a stop at 90 and a target at 120."""

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0)
        assert (await atlas.want(100)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
        await atlas.settle()
        harness.broker.sent.clear()
        await then(atlas)
        await atlas.settle()
        await atlas.stop()

    return harness.run(script)


def test_open_has_stop_and_target(harness: Harness) -> None:
    async def nothing(_atlas: Atlas) -> None:
        assert _orders(harness) == [("LMT", "SELL", 100, 120), ("STP", "SELL", 100, 90)]

    assert _long_100(harness, nothing) == 0
    harness.assert_consistent()


def test_quantities_and_prices_are_ones_ibkr_accepts(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=101.0)
        await atlas.want(33.9, price=100.12345, stop=90.0051, goal=119.999)
        await atlas.settle()
        assert sorted(_describe(order) for order in harness.broker.sent) == [
            ("LMT", "BUY", 33, 100.12),
            ("LMT", "SELL", 33, 120.0),
            ("STP", "SELL", 33, 90.01),
        ]
        assert (await atlas.want(0.9, "MSFT")).status == "no_delta"
        await atlas.stop()

    assert harness.run(script) == 0


def test_close(harness: Harness) -> None:
    async def close(atlas: Atlas) -> None:
        harness.broker.trade("AAPL", 110.0)
        await atlas.settle()
        assert (await atlas.want(0)).status == "submitted"
        await atlas.until(lambda: harness.broker.position("AAPL") == 0, "the exit")
        assert [_describe(o)[:3] for o in harness.broker.sent] == [("LMT", "SELL", 0)]
        assert harness.broker.sent[0].order.lmtPrice == 108.9, "1% below the broker's newest price"

    assert _long_100(harness, close) == 0
    assert _orders(harness) == []
    harness.assert_consistent()


def test_reduce_restores_stop_and_target_for_the_rest(harness: Harness) -> None:
    async def reduce(atlas: Atlas) -> None:
        assert (await atlas.want(40, stop=95, goal=130)).status == "submitted"
        await atlas.until(lambda: len(harness.broker.working_orders()) == 2, "a new stop and target")
        assert _orders(harness) == [("LMT", "SELL", 40, 130), ("STP", "SELL", 40, 95)]
        harness.assert_consistent()
        harness.broker.trade("AAPL", 94.0)

    assert _long_100(harness, reduce) == 0
    assert harness.broker.position("AAPL") == 0
    assert _orders(harness) == [], "the stop cancels the target"
    harness.assert_consistent()


def test_add_leaves_the_first_stop_and_target(harness: Harness) -> None:
    async def add(atlas: Atlas) -> None:
        assert (await atlas.want(150, stop=95, goal=130)).status == "submitted"

    assert _long_100(harness, add) == 0
    assert _orders(harness) == [
        ("LMT", "SELL", 50, 130),
        ("LMT", "SELL", 100, 120),
        ("STP", "SELL", 50, 95),
        ("STP", "SELL", 100, 90),
    ]
    harness.assert_consistent()


def test_reverse_closes_before_it_opens(harness: Harness) -> None:
    async def reverse(atlas: Atlas) -> None:
        assert (await atlas.want(-50, stop=110, goal=80)).status == "submitted"
        await atlas.until(lambda: harness.broker.position("AAPL") == -50, "the short entry")

    assert _long_100(harness, reverse) == 0
    sides = [(o.order.action, o.quantity) for o in harness.broker.sent]
    assert sides == [("SELL", 100), ("SELL", 50), ("BUY", 50), ("BUY", 50)]
    assert _orders(harness) == [("LMT", "BUY", 50, 80), ("STP", "BUY", 50, 110)]
    harness.assert_consistent()


def test_stop_fills_while_it_is_being_cancelled(harness: Harness) -> None:
    """The position is gone, so an exit order would open a short position."""

    async def close(atlas: Atlas) -> None:
        stop = next(o for o in harness.broker.working_orders() if o.order.orderType == "STP")
        manager = atlas.execution_manager
        assert manager is not None
        original = manager._gateway.cancel_order

        async def cancel(order_id: int) -> None:
            harness.broker.faults.fill_when_cancelled = order_id == stop.order_id
            await original(order_id)

        manager._gateway.cancel_order = cancel
        assert (await atlas.want(0)).status == "no_delta"

    assert _long_100(harness, close) == 0
    assert harness.broker.sent == []
    assert harness.broker.position("AAPL") == 0
    harness.assert_consistent()


@pytest.mark.parametrize("target", [0, 40, -50])
def test_no_exit_without_confirmed_cancels(harness: Harness, caplog: pytest.LogCaptureFixture, target: int) -> None:
    async def change(atlas: Atlas) -> None:
        harness.broker.faults.ignore_cancels = True
        result = await atlas.want(target)
        assert result.rejection_reason == "cancel_not_confirmed"
        await atlas.settle()
        assert harness.broker.sent == []

    assert _long_100(harness, change) == 0
    assert _orders(harness) == [("LMT", "SELL", 100, 120), ("STP", "SELL", 100, 90)]
    assert any(r.levelno == logging.CRITICAL and "No exit sent" in r.message for r in caplog.records)
    harness.assert_consistent()


@pytest.mark.parametrize("filled", [0, 30])
def test_exit_that_does_not_fill_puts_the_stop_back(harness: Harness, filled: int) -> None:
    async def close(atlas: Atlas) -> None:
        broker = harness.broker
        broker.market_open = False  # orders are accepted, and nothing trades
        assert (await atlas.want(0)).status == "submitted"
        if filled:
            await atlas.until(lambda: broker.sent, "the exit order")
            broker.fill(broker.sent[0].order_id, filled, 99.5)
        left = 100 - filled
        await atlas.until(lambda: len(broker.sent) == 5, "three attempts, a stop and a target")
        await atlas.settle()
        assert _orders(harness) == [("LMT", "SELL", left, 120), ("STP", "SELL", left, 90)]

    assert _long_100(harness, close) == 0
    assert harness.broker.position("AAPL") == 100 - filled
    harness.assert_consistent()


def test_second_change_during_an_exit_is_refused(harness: Harness) -> None:
    async def close_twice(atlas: Atlas) -> None:
        harness.broker.market_open = False
        await atlas.want(0)
        assert (await atlas.want(0)).rejection_reason == "position_change_in_progress"
        await atlas.until(lambda: len(harness.broker.sent) == 5, "the exit to give up")

    assert _long_100(harness, close_twice) == 0
    harness.assert_consistent()


def test_shutdown_during_an_exit_restores_the_stop(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 60.0)

    async def close(atlas: Atlas) -> None:
        harness.broker.market_open = False
        await atlas.want(0)

    assert _long_100(harness, close) == 0
    assert _orders(harness) == [("LMT", "SELL", 100, 120), ("STP", "SELL", 100, 90)]
    harness.assert_consistent()


def test_unchanged_target_leaves_a_working_entry_alone(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=101.0)
        await atlas.want(50)
        await atlas.settle()
        assert (await atlas.want(50)).status == "no_delta"
        assert len(broker.sent) == 3

        assert (await atlas.want(70)).status == "submitted"
        await atlas.settle()
        assert _orders(harness) == [("LMT", "BUY", 70, 100), ("LMT", "SELL", 70, 120), ("STP", "SELL", 70, 90)]

        assert (await atlas.want(0)).status == "no_delta"
        await atlas.settle()
        assert _orders(harness) == [], "a strategy that wants nothing keeps no entry"
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


@pytest.mark.parametrize("target", [0, 10, 20, 80, -30])
def test_target_changes_when_an_entry_is_partly_filled(harness: Harness, target: int) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=101.0)
        order_id = (await atlas.want(50)).order_id
        await atlas.settle()
        assert order_id is not None
        broker.fill(order_id, 20, 100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 20, "the partial fill")
        broker.trade("AAPL", 100.0) if target > 20 else None
        stop, goal = (90, 120) if target >= 0 else (110, 80)
        await atlas.want(target, stop=stop, goal=goal, last=101.0)
        if target >= 0:
            await atlas.until(lambda: atlas.held("trend", "AAPL") == target, "the new position")
        else:
            await atlas.until(lambda: atlas.held("trend", "AAPL") == target, "the short position")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    covered = sum(o.remaining for o in harness.broker.working_orders() if o.order.orderType == "STP")
    assert covered == abs(target), "stops cover the position exactly"
    harness.assert_consistent()


@pytest.mark.parametrize(("command", "left"), [("flatten", 0), ("reduce", 70)])
def test_operator_commands(harness: Harness, command: str, left: int) -> None:
    async def operate(atlas: Atlas) -> None:
        assert atlas.shutdown_manager is not None
        atlas.shutdown_manager._state_persistence._check_conn().execute(
            "INSERT INTO strategy_state (strategy_name, current_state, last_transition_at) VALUES ('trend', 'active', '')"
        )
        config = load_and_validate_config(harness.folder / "config.yaml")
        args = argparse.Namespace(strategy="trend", symbol="AAPL", quantity=30.0)
        assert await live._run_cli_command(config, command, args) == 0
        await atlas.until(lambda: atlas.held("trend", "AAPL") == left, "the operator's position")

    assert _long_100(harness, operate) == 0
    stops = [("LMT", "SELL", left, 120), ("STP", "SELL", left, 90)] if left else []
    assert _orders(harness) == stops, "the strategy's own prices stay"
    harness.assert_consistent()


def test_kill_switch_during_an_exit_takes_over(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exit must not put a stop back, because the liquidation sells the position."""
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 60.0)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=100.0)
        await atlas.want(100)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
        broker.market_open = False
        await atlas.want(0)
        broker.sent.clear()
        (harness.folder / "data/KILLSWITCH_PAPER").touch()
        await atlas.until(lambda: broker.sent, "the liquidation order")

    assert harness.run(script) == 1
    assert [(o.order.action, o.quantity) for o in harness.broker.sent] == [("SELL", 100)]
    assert len(harness.broker.working_orders()) == 1
