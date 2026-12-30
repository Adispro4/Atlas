"""Tests of the simulated broker itself."""

from __future__ import annotations

import threading
from datetime import date
from typing import Any

import pytest
from ibapi.client import EClient
from ibapi.execution import ExecutionFilter
from ibapi.order import Order
from ibapi.order_cancel import OrderCancel
from ibapi.wrapper import EWrapper

from tests.e2e.sim_broker import SimBroker


class Client(EWrapper, EClient):  # type: ignore[misc]
    """Records callbacks, as the Atlas gateway would receive them."""

    def __init__(self) -> None:
        EWrapper.__init__(self)
        EClient.__init__(self, wrapper=self)
        self.events: list[tuple[str, tuple[Any, ...]]] = []
        self._thread: threading.Thread | None = None

    def __getattribute__(self, name: str) -> Any:
        if name in _CALLBACKS:
            return lambda *args: self.events.append((name, args))
        return super().__getattribute__(name)

    def start(self) -> Client:
        self.connect("127.0.0.1", 7497, 2)
        self._thread = threading.Thread(target=self.run)
        self._thread.start()
        return self

    def finish(self) -> None:
        self.disconnect()
        assert self._thread is not None
        self._thread.join(timeout=5)

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [args for event, args in self.events if event == name]


_CALLBACKS = frozenset(
    {
        "nextValidId",
        "orderStatus",
        "openOrder",
        "openOrderEnd",
        "execDetails",
        "execDetailsEnd",
        "commissionAndFeesReport",
        "error",
        "position",
        "positionEnd",
        "historicalData",
        "historicalDataEnd",
        "contractDetails",
        "contractDetailsEnd",
        "updatePortfolio",
        "accountDownloadEnd",
        "connectionClosed",
        "currentTime",
    }
)


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> SimBroker:
    sim = SimBroker()
    sim.install(monkeypatch)
    return sim


def _order(action: str, quantity: float, kind: str = "LMT", **fields: Any) -> Order:
    order = Order()
    order.action, order.totalQuantity, order.orderType, order.tif = action, quantity, kind, "DAY"
    order.transmit = True
    for name, value in fields.items():
        setattr(order, name, value)
    return order


def _bracket(client: Client, broker: SimBroker, tif: str = "OPG") -> None:
    contract = broker.contract("AAPL")
    client.placeOrder(1, contract, _order("BUY", 10, lmtPrice=102, tif=tif, transmit=False))
    client.placeOrder(2, contract, _order("SELL", 10, lmtPrice=120, tif="GTC", parentId=1, transmit=False))
    client.placeOrder(3, contract, _order("SELL", 10, "STP", auxPrice=90, tif="GTC", parentId=1))


def test_bracket_fills_in_the_auction_then_target_cancels_stop(broker: SimBroker) -> None:
    client = Client().start()
    _bracket(client, broker)
    assert broker.position("AAPL") == 0
    assert broker.worst_case_positions("AAPL") == (0, 10)

    broker.open_market(AAPL=101.0)
    assert broker.position("AAPL") == 10
    assert broker.fills[0].price == 101.0
    assert broker.worst_case_positions("AAPL") == (0, 10)

    broker.trade("AAPL", 121.0)
    client.finish()
    assert broker.position("AAPL") == 0
    assert broker.orders[3].status == "Cancelled"
    assert broker.working_orders() == []
    assert len(client.named("execDetails")) == 2
    assert client.named("commissionAndFeesReport")[0][0].commissionAndFees == 1.0


def test_an_order_for_a_group_that_has_filled_is_rejected(broker: SimBroker) -> None:
    client = Client().start()
    contract = broker.contract("AAPL")
    broker.open_market(AAPL=100.0)
    client.placeOrder(1, contract, _order("SELL", 10, lmtPrice=99, ocaGroup="pair"))
    client.placeOrder(2, contract, _order("SELL", 10, "STP", auxPrice=90, ocaGroup="pair"))
    client.finish()
    assert broker.position("AAPL") == -10
    assert broker.working_orders() == []
    assert [args[2] for args in client.named("error")] == [201]


def test_opening_limit_that_misses_is_cancelled_with_its_children(broker: SimBroker) -> None:
    client = Client().start()
    _bracket(client, broker)
    broker.open_market(AAPL=103.0)
    client.finish()
    assert broker.position("AAPL") == 0
    assert broker.working_orders() == []


def test_day_order_waits_for_its_price_and_expires_at_the_close(broker: SimBroker) -> None:
    client = Client().start()
    contract = broker.contract("AAPL")
    client.placeOrder(1, contract, _order("BUY", 10, lmtPrice=95))
    client.placeOrder(2, contract, _order("BUY", 5, lmtPrice=80))
    broker.open_market(AAPL=100.0)
    assert broker.position("AAPL") == 0
    broker.trade("AAPL", 94.5)
    assert broker.position("AAPL") == 10
    broker.close_market()
    client.finish()
    assert broker.orders[2].status == "Cancelled"


def test_bracket_is_held_back_until_transmitted(broker: SimBroker) -> None:
    client = Client().start()
    client.placeOrder(1, broker.contract("AAPL"), _order("BUY", 10, lmtPrice=102, transmit=False))
    broker.open_market(AAPL=100.0)
    client.finish()
    assert broker.position("AAPL") == 0


def test_executions_and_positions_are_reported_after_a_reconnect(broker: SimBroker) -> None:
    first = Client().start()
    first.placeOrder(1, broker.contract("AAPL"), _order("BUY", 10, lmtPrice=101))
    broker.drop_connection()
    broker.open_market(AAPL=100.0)

    assert first._thread is not None
    first._thread.join(timeout=5)
    assert len(first.named("connectionClosed")) == 1
    assert first.named("execDetails") == []

    second = Client().start()
    second.reqExecutions(7, ExecutionFilter())
    second.reqPositions()
    second.reqAllOpenOrders()
    second.finish()
    req_id, _contract, execution = second.named("execDetails")[0]
    assert (req_id, execution.orderId, float(execution.shares), execution.side) == (7, 1, 10, "BOT")
    assert float(second.named("position")[0][2]) == 10
    assert second.named("openOrder") == []
    assert len(second.named("openOrderEnd")) == 1


def test_reports_repeat_and_go_missing_on_request(broker: SimBroker) -> None:
    client = Client().start()
    broker.faults.repeat_events = 2
    broker.faults.drop_order_status = True
    client.placeOrder(1, broker.contract("AAPL"), _order("BUY", 10, lmtPrice=101))
    broker.open_market(AAPL=100.0)
    client.finish()
    assert client.named("orderStatus") == []
    assert len({e[2].execId for e in client.named("execDetails")}) == 1
    assert len(client.named("execDetails")) == 2


def test_partial_fill_leaves_the_rest_working(broker: SimBroker) -> None:
    client = Client().start()
    client.placeOrder(1, broker.contract("AAPL"), _order("BUY", 10, lmtPrice=95))
    broker.open_market(AAPL=100.0)
    broker.fill(1, 4, 95.0)
    client.cancelOrder(1, OrderCancel())
    client.finish()
    assert broker.position("AAPL") == 4
    assert broker.orders[1].status == "Cancelled"
    codes = [e[2] for e in client.named("error")]
    assert codes == [202]


def test_trading_hours_and_history_follow_the_calendar(harness: Any) -> None:
    broker = harness.broker
    broker.holidays.add(date(2027, 1, 1))
    broker.half_days.add(date(2026, 12, 31))
    hours = broker.liquid_hours().split(";")
    assert hours[0] == "20261229:0930-20261229:1600"
    assert hours[2] == "20261231:0930-20261231:1300"
    assert hours[3] == "20270101:CLOSED"
    broker.add_history("AAPL", [1.0, 2.0, 3.0], last=date(2026, 12, 28))
    assert [row[0].day for row in broker.bars["AAPL"]] == [24, 25, 28]
