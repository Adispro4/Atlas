"""E2, E3 and E9: restarts, crashes and lost connections. Fills count, and every position keeps its stop."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from src.execution.orders import position_changes
from src.execution.positions.position_monitor import PositionMonitor
from src.gateway.gateway import IBKRGateway


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.e2e.harness import Atlas, Harness
    from tests.e2e.sim_broker import SimOrder

type Script = Callable[[Atlas], Awaitable[None]]


@pytest.fixture(autouse=True)
def _short_waits(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(IBKRGateway, "_RTH_BACKOFF_DELAYS", (0.3,))
    harness.set_time("2026-12-29T10:30:00")
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}


def _price(sim: SimOrder) -> float:
    return float(sim.order.auxPrice if sim.order.orderType == "STP" else sim.order.lmtPrice)


def _orders(harness: Harness) -> list[tuple[str, str, float, float]]:
    """Working orders as (type, action, quantity, price)."""
    return sorted((o.order.orderType, o.order.action, o.remaining, _price(o)) for o in harness.broker.working_orders())


def _protected(quantity: int) -> list[tuple[str, str, float, float]]:
    return [("LMT", "SELL", quantity, 120), ("STP", "SELL", quantity, 90)]


async def _buy_100(harness: Harness, atlas: Atlas) -> None:
    await atlas.started()
    harness.broker.open_market(AAPL=100.0)
    assert (await atlas.want(100)).status == "submitted"
    await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
    await atlas.settle()


async def _nothing(_atlas: Atlas) -> None:
    """Start and stop."""


def _restart(harness: Harness, then: Script = _nothing) -> int:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        await then(atlas)
        await atlas.stop()

    return harness.run(script)


def _crash_after(harness: Harness, before: Script) -> None:
    async def script(atlas: Atlas) -> None:
        await before(atlas)
        harness.crash()

    assert harness.run(script) == -1


def _crash_reports(harness: Harness) -> int:
    return len(list(harness.folder.glob("logs/incidents/*_crash_detected.json")))


# ── Restarts ─────────────────────────────────────────────────────────────


def test_restart_leaves_a_protected_position_alone(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        await atlas.stop()

    assert harness.run(script) == 0
    harness.broker.sent.clear()
    assert _restart(harness) == 0
    assert harness.broker.sent == []
    assert "cancelOrder" not in harness.broker.calls
    assert _orders(harness) == _protected(100)
    assert _crash_reports(harness) == 0
    harness.assert_consistent()


def test_stop_that_filled_while_atlas_was_down(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        await atlas.stop()

    assert harness.run(script) == 0
    harness.broker.trade("AAPL", 89.0)
    assert _restart(harness) == 0
    assert harness.rows("live_state", "SELECT side, quantity, fill_price, commission FROM strategy_trades") == [
        ("BUY", 100, 100, 1),
        ("SELL", 100, 89, 1),
    ]
    assert harness.rows(
        "audit", "SELECT order_type, status FROM order_audit WHERE parent_id != 0 ORDER BY order_type"
    ) == [
        ("LMT", "CANCELLED"),
        ("STP", "FILLED"),
    ]
    harness.assert_consistent()


def test_entry_that_fills_while_atlas_is_down(harness: Harness) -> None:
    """Part fills before the crash and the rest after it."""

    async def enter(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=101.0)
        order_id = (await atlas.want(100)).order_id
        assert order_id is not None
        await atlas.settle()
        harness.broker.fill(order_id, 30, 100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 30, "the first part")

    _crash_after(harness, enter)
    harness.broker.trade("AAPL", 99.5)
    assert harness.broker.position("AAPL") == 100

    async def check(atlas: Atlas) -> None:
        assert atlas.held("trend", "AAPL") == 100

    assert _restart(harness, check) == 0
    assert harness.rows("live_state", "SELECT quantity, fill_price FROM strategy_trades ORDER BY id") == [
        (30, 100),
        (70, 99.5),
    ]
    assert _orders(harness) == _protected(100)
    assert _crash_reports(harness) == 1
    harness.assert_consistent()


def test_rest_of_the_entry_expires_while_atlas_is_down(harness: Harness) -> None:
    async def enter(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=101.0)
        order_id = (await atlas.want(100)).order_id
        assert order_id is not None
        await atlas.settle()
        harness.broker.fill(order_id, 30, 100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 30, "the first part")

    _crash_after(harness, enter)
    harness.broker.cancel_as_broker(min(harness.broker.orders))
    assert _restart(harness) == 0
    assert _orders(harness) == _protected(30), "the stop must not sell more than the position"
    harness.assert_consistent()


@pytest.mark.parametrize("filled", [0, 100])
def test_order_that_arrived_although_atlas_crashed_before_recording_it(harness: Harness, filled: int) -> None:
    async def enter(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=101.0)
        await atlas.want(100)
        await atlas.settle()
        assert atlas.execution_manager is not None
        conn = atlas.execution_manager._get_audit_conn()
        conn.execute("UPDATE order_audit SET status = 'PENDING_SUBMIT', perm_id = NULL, submitted_at = NULL")
        conn.commit()

    _crash_after(harness, enter)
    if filled:
        harness.broker.trade("AAPL", 100.0)

    async def check(atlas: Atlas) -> None:
        assert atlas.held("trend", "AAPL") == filled

    assert _restart(harness, check) == 0
    if filled:
        assert _orders(harness) == _protected(100)
    harness.assert_consistent()


def test_crash_in_the_middle_of_an_exit(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stop is cancelled, and the exit order is still working."""
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 60.0)

    async def close(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        harness.broker.market_open = False
        await atlas.want(0)
        await atlas.settle()

    _crash_after(harness, close)
    assert [o[:3] for o in _orders(harness)] == [("LMT", "SELL", 100)]

    assert _restart(harness) == 0
    assert _orders(harness) == _protected(100)
    harness.assert_consistent()


def test_position_without_a_known_stop_pauses_its_strategy(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    harness.add_strategy("trend", lambda _data: {"signal": 0})

    async def lose_the_stop(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        assert atlas.execution_manager is not None
        conn = atlas.execution_manager._get_audit_conn()
        conn.execute("DELETE FROM order_audit WHERE parent_id != 0")
        conn.commit()

    _crash_after(harness, lose_the_stop)
    for order in harness.broker.working_orders():
        harness.broker.cancel_as_broker(order.order_id)
    harness.set_time("2026-12-29T10:40:00")
    assert _restart(harness) == 0
    assert any(r.levelno == logging.CRITICAL and "has no stop" in r.message for r in caplog.records)
    assert harness.rows("live_state", "SELECT current_state FROM strategy_state") == [("paused",)]


# ── Lost connections ─────────────────────────────────────────────────────


async def _reconnected(atlas: Atlas) -> None:
    await atlas.until(lambda: not atlas.gateway.is_connected, "the connection to drop")
    await atlas.until(lambda: atlas.gateway.is_connected, "the reconnection")
    await atlas.settle(0.6)


def test_stop_that_filled_while_disconnected(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        harness.broker.drop_connection()
        harness.broker.trade("AAPL", 89.0)
        await _reconnected(atlas)
        assert atlas.held("trend", "AAPL") == 0
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("audit", "SELECT COUNT(*) FROM order_audit WHERE status = 'CANCELLED'") == [(1,)]
    harness.assert_consistent()


def test_stop_that_vanished_while_disconnected(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        harness.broker.drop_connection()
        for order in harness.broker.working_orders():
            harness.broker.cancel_as_broker(order.order_id)
        await _reconnected(atlas)
        assert _orders(harness) == _protected(100)
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


def test_tws_regaining_its_own_link_counts_as_a_reconnection(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        harness.broker.calls.clear()
        harness.broker._broadcast("error", -1, 0, 1102, "Connectivity between IBKR and TWS has been restored")
        await atlas.until(lambda: "reqExecutions" in harness.broker.calls, "a new check")
        await atlas.settle()
        assert _orders(harness) == _protected(100)
        await atlas.stop()

    assert harness.run(script) == 0


def test_daily_halt_cancels_entries_after_a_reconnection(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        harness.broker.trade("AAPL", 101.0)
        assert (await atlas.want(50, "MSFT", last=50.0, stop=45.0, goal=60.0)).status == "submitted"
        harness.broker.drop_connection()
        breaker = atlas.daily_breaker
        assert breaker is not None
        breaker._halt_date = None
        breaker._daily_halt_active = True  # halted while no cancel could be sent
        await _reconnected(atlas)
        assert _orders(harness) == _protected(100), "the entry is gone and the stop stays"
        await atlas.stop()

    assert harness.run(script) == 0


# ── Positions changed in TWS ─────────────────────────────────────────────


def test_position_closed_in_tws_leaves_no_stop_behind(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PositionMonitor, "_STALE_TIMING_LAG_THRESHOLD", 1)
    harness.config["monitoring"]["position_poll_interval_sec"] = 5

    async def script(atlas: Atlas) -> None:
        await _buy_100(harness, atlas)
        harness.broker._book("AAPL", -100, 100.0)
        await atlas.until(lambda: harness.broker.working_orders() == [], "the stop to be cancelled", timeout=15)
        assert atlas.held("trend", "AAPL") == 0
        await atlas.stop()

    assert harness.run(script, timeout=30) == 0
