"""Tests of the simulated broker itself."""

from __future__ import annotations

import threading
from datetime import date
from typing import Any

import pytest
from ibapi.client import EClient
from ibapi.contract import Contract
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
        "marketRule",
        "historicalSchedule",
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


# ── London ───────────────────────────────────────────────────────────────


@pytest.fixture
def london(broker: SimBroker) -> SimBroker:
    broker.london = {"VUAG": "GBP"}
    return broker


def _asked_for(symbol: str, currency: str, exchange: str) -> Contract:
    contract = Contract()
    contract.symbol, contract.secType, contract.exchange = symbol, "STK", "SMART"
    contract.currency, contract.primaryExchange = currency, exchange
    return contract


def test_a_london_fund_is_found_only_with_its_listing(london: SimBroker) -> None:
    client = Client().start()
    client.reqContractDetails(1, _asked_for("VUAG", "GBP", "LSEETF"))
    client.reqContractDetails(2, _asked_for("CSPX", "USD", "LSEETF"))  # the calendar fund, without being listed
    client.reqContractDetails(3, _asked_for("VUAG", "GBP", ""))
    client.reqContractDetails(4, _asked_for("VUAG", "USD", "LSEETF"))
    client.placeOrder(5, _asked_for("VUAG", "GBP", ""), _order("BUY", 10, lmtPrice=100))
    client.finish()

    (vuag, cspx) = [args[1] for args in client.named("contractDetails")]
    assert (vuag.contract.currency, vuag.contract.primaryExchange, vuag.timeZoneId) == ("GBP", "LSEETF", "MET")
    assert (cspx.contract.currency, vuag.priceMagnifier) == ("USD", 1)
    assert vuag.contract.conId != cspx.contract.conId
    assert [(args[0], args[2]) for args in client.named("error")] == [(3, 200), (4, 200), (5, 200)]
    assert london.sent == []


def test_london_hours_and_holidays_are_its_own(harness: Any) -> None:
    broker = harness.broker
    broker.london = {"VUAG": "GBP"}
    broker.london_holidays = {date(2027, 1, 1)}
    broker.london_half_days = {date(2026, 12, 31)}
    hours = broker.liquid_hours(market="LONDON").split(";")
    assert hours[0] == "20261229:0900-20261229:1750"
    assert hours[2:4] == ["20261231:0900-20261231:1330", "20270101:CLOSED"]
    assert broker.liquid_hours().split(";")[2] == "20261231:0930-20261231:1600"


@pytest.mark.parametrize(
    ("symbol", "price", "valid"),
    [
        ("VUAG", 99.99, True),
        ("VUAG", 100.02, True),
        ("VUAG", 100.01, False),
        ("VUSA", 109.7525, True),
        ("VUSA", 109.751, False),
        ("CSPX", 800.75, True),
        ("CSPX", 800.755, False),
        ("AAPL", 0.9999, True),
        ("AAPL", 1.005, False),
    ],
)
def test_a_price_between_two_steps_is_rejected(london: SimBroker, symbol: str, price: float, valid: bool) -> None:
    london.london |= {"VUSA": "GBP"}
    client = Client().start()
    client.placeOrder(1, london.contract(symbol), _order("BUY", 10, lmtPrice=price))
    client.finish()
    assert [args[2] for args in client.named("error")] == ([] if valid else [110])
    assert len(london.sent) == valid


def test_the_market_rule_gives_the_steps(london: SimBroker) -> None:
    client = Client().start()
    client.reqContractDetails(1, london.contract("VUAG"))
    client.finish()
    ((_, details),) = client.named("contractDetails")
    client = Client().start()
    client.reqMarketRule(int(details.marketRuleIds.split(",")[0]))
    client.finish()
    ((_, increments),) = client.named("marketRule")
    assert [(step.lowEdge, step.increment) for step in increments] == [(0.0, 0.01), (100.0, 0.02)]


@pytest.mark.parametrize(("tif", "code"), [("OPG", 201), ("AUC", 202)])
def test_london_takes_no_orders_for_the_auction_only(london: SimBroker, tif: str, code: int) -> None:
    client = Client().start()
    client.placeOrder(1, london.contract("VUAG"), _order("SELL", 10, "MKT", tif=tif))
    client.finish()
    assert [args[2] for args in client.named("error")] == [code]


@pytest.mark.parametrize("most", [None, 4])
def test_a_day_order_waits_for_the_open_of_its_own_market(london: SimBroker, most: float | None) -> None:
    client = Client().start()
    client.placeOrder(1, london.contract("VUAG"), _order("BUY", 10, "MKT", tif="DAY"))
    client.placeOrder(2, london.contract("AAPL"), _order("BUY", 10, "MKT", tif="OPG"))
    london.faults.market_order_fills = most
    london.open_market("LONDON", VUAG=112.0, AAPL=100.0)
    assert (london.position("VUAG"), london.position("AAPL")) == (most or 10, 0)
    assert not london.market_open, "New York is still closed"
    london.close_market()
    assert london.orders[1].working == bool(most)
    london.close_market("LONDON")
    client.finish()
    assert not london.orders[1].working
    assert {args[0].currency for args in client.named("commissionAndFeesReport")} == {"GBP"}


# ── Stop entries ─────────────────────────────────────────────────────────


def _stop_limit(client: Client, broker: SimBroker) -> None:
    client.placeOrder(1, broker.contract("AAPL"), _order("BUY", 10, "STP LMT", auxPrice=100, lmtPrice=102))


def test_a_stop_limit_order_triggers_and_fills_within_its_limit(broker: SimBroker) -> None:
    client = Client().start()
    _stop_limit(client, broker)
    broker.open_market(AAPL=98.0)
    assert broker.position("AAPL") == 0
    broker.trade("AAPL", 101.0)
    client.finish()
    assert (broker.position("AAPL"), broker.fills[0].price) == (10, 101.0)


def test_a_stop_limit_order_beyond_its_limit_fills_when_the_price_comes_back(broker: SimBroker) -> None:
    client = Client().start()
    _stop_limit(client, broker)
    broker.open_market(AAPL=105.0)
    assert broker.position("AAPL") == 0
    broker.trade("AAPL", 99.0)  # below the level again, but it has triggered
    client.finish()
    assert (broker.position("AAPL"), broker.fills[0].price) == (10, 99.0)


def test_a_stop_limit_order_that_never_triggers_expires_at_the_close(broker: SimBroker) -> None:
    client = Client().start()
    _stop_limit(client, broker)
    broker.open_market(AAPL=98.0)
    broker.trade("AAPL", 99.99)
    broker.close_market()
    client.finish()
    assert broker.position("AAPL") == 0
    assert broker.orders[1].status == "Cancelled"


@pytest.mark.parametrize(
    ("kind", "level", "limit"), [("STP LMT", 100.005, 102.0), ("STP LMT", 100.0, 102.005), ("STP", 100.005, 0.0)]
)
def test_a_stop_order_off_the_price_step_is_rejected(broker: SimBroker, kind: str, level: float, limit: float) -> None:
    client = Client().start()
    client.placeOrder(1, broker.contract("AAPL"), _order("BUY", 10, kind, auxPrice=level, lmtPrice=limit))
    client.finish()
    assert [args[2] for args in client.named("error")] == [110]
    assert broker.sent == []
