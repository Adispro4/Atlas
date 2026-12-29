"""Fills, commissions and rejections reach the ledger and the order record exactly once."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from ibapi.order import Order


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness


async def _place(atlas: Atlas, harness: Harness, *, quantity: int = 10, price: float = 100.0) -> int:
    """Record a buy order the way ``submit_signal`` does, then send it."""
    manager = atlas.execution_manager
    assert manager is not None
    (order_id,) = manager._order_id_dispenser.allocate(1)
    now = datetime.now(UTC).isoformat()
    conn = manager._get_audit_conn()
    conn.execute(
        "INSERT INTO order_audit (order_id, strategy_name, symbol, action, order_type, quantity, limit_price, "
        "status, remaining_qty, parent_id, timeframe, created_at, last_updated_at) "
        "VALUES (?, 'trend', 'AAPL', 'BUY', 'LMT', ?, ?, 'SUBMITTED', ?, 0, '1 day', ?, ?)",
        (order_id, quantity, price, quantity, now, now),
    )
    conn.commit()
    order = Order()
    order.action, order.orderType, order.totalQuantity, order.lmtPrice = "BUY", "LMT", quantity, price
    order.tif, order.transmit = "DAY", True
    await atlas.gateway.place_order(order_id, harness.broker.contract("AAPL"), order)
    return order_id


ORDER = "SELECT status, filled_qty, remaining_qty, avg_fill_price, perm_id IS NOT NULL FROM order_audit"
TRADES = "SELECT side, quantity, fill_price, commission FROM strategy_trades ORDER BY id"


@pytest.mark.parametrize("status_events_missing", [False, True])
def test_repeated_events_count_once(harness: Harness, status_events_missing: bool) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=101.0)
        broker.faults.repeat_events = 3
        broker.faults.drop_order_status = status_events_missing
        order_id = await _place(atlas, harness)
        await atlas.until(lambda: order_id in broker.orders, "the order to arrive")
        broker.fill(order_id, 4, 99.5)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 4, "the first fill")
        assert harness.rows("audit", ORDER) == [
            ("PARTIAL_FILL" if status_events_missing else "SUBMITTED", 4, 6, 99.5, 1)
        ]
        broker.fill(order_id, 6, 99.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the second fill")
        await atlas.settle()
        assert atlas.held("trend", "AAPL") == 10
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("audit", ORDER) == [("FILLED", 10, 0, pytest.approx(99.2), 1)]
    assert harness.rows("live_state", TRADES) == [("BUY", 4, 99.5, 1), ("BUY", 6, 99.0, 1)]
    harness.assert_consistent()


def test_corrected_execution_is_reported_and_not_applied(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=101.0)
        order_id = await _place(atlas, harness)
        await atlas.until(lambda: order_id in broker.orders, "the order to arrive")
        fill = broker.fill(order_id, 10, 99.5)
        corrected = dataclasses.replace(fill, exec_id=fill.exec_id[:-1] + "2", price=99.0)
        broker._broadcast("execDetails", -1, fill.order.contract, broker._execution(corrected))
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("live_state", TRADES) == [("BUY", 10, 99.5, 1)]
    assert harness.rows("live_state", "SELECT symbol, event_type FROM risk_events WHERE strategy_name = 'trend'") == [
        ("AAPL", "execution_correction")
    ]


@pytest.mark.parametrize(
    ("code", "text", "risk_events"),
    [(201, "Order rejected - reason:Margin", 1), (110, "The price does not conform to the minimum price variation", 0)],
)
def test_refused_order_stops_counting_as_working(harness: Harness, code: int, text: str, risk_events: int) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.faults.reject_orders = (code, text)
        await _place(atlas, harness)
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("audit", "SELECT status, error_code, rejection_reason FROM order_audit") == [
        ("REJECTED", code, text)
    ]
    assert harness.rows("live_state", "SELECT COUNT(*) FROM risk_events WHERE strategy_name = 'trend'") == [
        (risk_events,)
    ]


def test_notes_and_late_cancels_do_not_reject_or_halt(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        broker, manager = harness.broker, atlas.execution_manager
        assert manager is not None
        order_id = await _place(atlas, harness)
        note = "Order Message:\nBUY 10 AAPL\nWarning: your order will not be placed at the exchange until 09:30:00"
        broker._broadcast("error", order_id, 0, 399, note)
        await atlas.settle()
        assert harness.rows("audit", "SELECT status FROM order_audit") == [("SUBMITTED",)]

        broker.open_market(AAPL=99.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the fill")
        await atlas.gateway.cancel_order(order_id)
        broker._broadcast("error", order_id, 0, 10147, "OrderId that needs to be cancelled is not found.")
        await atlas.settle()
        assert harness.rows("audit", "SELECT status FROM order_audit") == [("FILLED",)]
        assert not manager._liquidation_in_progress
        await atlas.stop()

    assert harness.run(script) == 0


def test_orders_of_other_api_clients_are_ignored(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=101.0)
        order_id = await _place(atlas, harness)
        await atlas.until(lambda: order_id in broker.orders, "the order to arrive")
        fill = broker.fill(order_id, 10, 99.5)
        others: Any = broker._execution(dataclasses.replace(fill, exec_id="0000e0d5.99999999.01.01"))
        others.clientId, others.permId = 77, 123
        broker._broadcast("execDetails", -1, fill.order.contract, others)
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert len(harness.rows("live_state", TRADES)) == 1
