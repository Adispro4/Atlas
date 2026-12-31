"""A simulated TWS for end-to-end tests of ``live.py``.

``SimBroker.install()`` replaces the network methods of ``ibapi.client.EClient``.
Everything above that boundary is the real Atlas code, including the gateway,
its callback thread and its reconnection logic. Callbacks are delivered on the
ibapi message thread, through the same ``EWrapper`` methods TWS uses.

The broker outlives an Atlas process, so a test can stop Atlas, let orders fill,
and start it again.

What it models: orders and brackets, one-cancels-other groups, stop and
stop-limit orders, the opening
auction, day orders expiring, partial fills, positions, executions with IDs and
commissions, historical daily bars, trading hours, account marks and values, and
the exchange rate between GBP and USD, which is 1 unless a test sets it. It has no
market data subscription, so ``reqMktData`` answers with error 10089, as Adam's
account does.

US stocks are all symbols that are not in ``london``. Those listed there trade in
London, with hours, holidays, currency, price steps and an opening auction of
their own, and each market is opened and closed by itself.
"""

from __future__ import annotations

import itertools
import queue
import threading
from copy import copy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ibapi.client import EClient
from ibapi.commission_and_fees_report import CommissionAndFeesReport
from ibapi.common import BarData, HistoricalSession, PriceIncrement
from ibapi.contract import Contract, ContractDetails
from ibapi.execution import Execution
from ibapi.order import Order
from ibapi.order_state import OrderState
from ibapi.wrapper import EWrapper


if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

ET = ZoneInfo("US/Eastern")
ACCOUNT = "DU0000000"
UNSET_DOUBLE = 1.7976931348623157e308

_LSE = "LSEETF"
_CALENDAR = {"CSPX": "USD"}
"""The fund whose hours stand for London. IBKR knows it whether or not a strategy trades it."""
_ZONES = {"US": "US/Eastern", "LONDON": "MET"}
"""The time zone in which IBKR gives the hours. MET is one hour ahead of London."""
_HOURS = {"US": ("0930", "1600", "1300"), "LONDON": ("0900", "1750", "1330")}
"""Open, close and the close of a half day, as IBKR sends them."""
_US_STEPS = [(0.0, 0.0001), (1.0, 0.01)]
_LONDON_STEPS = {"VUAG": [(0.0, 0.01), (100.0, 0.02)], "VUSA": [(0.0, 0.0025)]}
_OTHER_LONDON_STEPS = [(0.0, 0.01)]

_TWS = 0
"""Client ID of what somebody does in TWS itself."""

_WORKING = frozenset({"PreSubmitted", "Submitted", "PendingCancel"})


@dataclass
class SimOrder:
    """One order as the broker sees it."""

    order_id: int
    client_id: int
    perm_id: int
    contract: Contract
    order: Any
    status: str = "PreSubmitted"
    filled: float = 0.0
    notional: float = 0.0
    last_price: float = 0.0
    triggered: bool = False
    """Whether the price has reached the stop price of a stop-limit order, which then is a limit order."""

    @property
    def symbol(self) -> str:
        return str(self.contract.symbol)

    @property
    def quantity(self) -> float:
        return float(self.order.totalQuantity)

    @property
    def remaining(self) -> float:
        return self.quantity - self.filled

    @property
    def working(self) -> bool:
        return self.status in _WORKING

    @property
    def sign(self) -> int:
        return 1 if self.order.action == "BUY" else -1

    @property
    def is_opening(self) -> bool:
        """Waits for an opening auction."""
        return bool(self.order.tif == "OPG")


@dataclass
class SimFill:
    """One execution, with everything needed to report it again later."""

    exec_id: str
    order: SimOrder
    shares: float
    price: float
    cum_qty: float
    avg_price: float
    when: datetime
    commission: float = 1.0


@dataclass
class SimPosition:
    quantity: float = 0.0
    avg_cost: float = 0.0


@dataclass
class Faults:
    """Switches a test can set to make the broker misbehave."""

    ignore_cancels: bool = False
    fill_when_cancelled: bool = False
    drop_order_status: bool = False
    repeat_events: int = 1
    reject_orders: tuple[int, str] | None = None
    refuse_connections: bool = False
    ignore_history: bool = False
    auction_cancels: bool = False
    auction_ignores: bool = False
    market_order_fills: float | None = None
    """The most shares of a market order that fill. The rest waits, as on paper TWS on 31 December 2026."""
    no_market_rule: set[str] = field(default_factory=set)
    """Symbols whose price steps IBKR does not send."""
    no_account_values: bool = False


@dataclass
class SimBroker:
    """In-memory broker. Thread-safe: Atlas and the test may both call it."""

    prices: dict[str, float] = field(default_factory=dict)
    bars: dict[str, list[tuple[date, float, float, float, float, float]]] = field(default_factory=dict)
    holidays: set[date] = field(default_factory=set)
    half_days: set[date] = field(default_factory=set)
    london: dict[str, str] = field(default_factory=dict)
    """Symbols listed in London, with their currency."""
    london_holidays: set[date] = field(default_factory=set)
    london_half_days: set[date] = field(default_factory=set)
    unknown_symbols: set[str] = field(default_factory=set)
    faults: Faults = field(default_factory=Faults)
    account: str = ACCOUNT
    base_currency: str = "GBP"
    net_liquidation: float = 100_000.0
    cash: dict[str, float] = field(default_factory=lambda: {"GBP": 100_000.0})
    margin: dict[str, float] = field(
        default_factory=lambda: {
            "AvailableFunds": 90_000.0,
            "ExcessLiquidity": 92_000.0,
            "InitMarginReq": 10_000.0,
            "MaintMarginReq": 8_000.0,
        }
    )
    pound_in_dollars: float | None = 1.0
    """The exchange rate now. ``None``: IBKR sends none."""
    past_pound_in_dollars: dict[date, float] = field(default_factory=dict)
    """The rate at the end of past days, where it was not the one of now."""
    position_currencies: dict[str, str] = field(default_factory=dict)
    """Positions held on a listing in another currency than the USD one that Atlas finds."""
    converted: dict[str, float] = field(default_factory=dict)
    """Currencies that were converted into dollars. TWS lists them among the positions, as the pair with the dollar."""

    def __post_init__(self) -> None:
        self._lock = threading.RLock()
        self._clients: dict[int, tuple[Any, queue.Queue[Callable[[], None] | None]]] = {}
        self._perm_ids = itertools.count(900_001)
        self._exec_ids = itertools.count(1)
        self._con_ids: dict[str, int] = {}
        self._rule_ids: dict[str, int] = {}
        self._open: set[str] = set()
        self._held_back: dict[int, SimOrder] = {}
        self._account_subscribers: set[int] = set()
        self._position_subscribers: set[int] = set()
        self.orders: dict[int, SimOrder] = {}
        self.fills: list[SimFill] = []
        self.positions: dict[str, SimPosition] = {}
        self.rejected: list[tuple[str, int]] = []
        self.calls: list[str] = []
        self.sent: list[SimOrder] = []
        self.moved_limits: list[tuple[str, float]] = []

    # ── Markets ──────────────────────────────────────────────────────────

    def listed_currency(self, symbol: str) -> str | None:
        """The currency of a London listing, or ``None`` for a US stock."""
        if not self.london:
            return None
        return (_CALENDAR | self.london).get(symbol)

    def market_of(self, symbol: str) -> str:
        return "US" if self.listed_currency(symbol) is None else "LONDON"

    @property
    def market_open(self) -> bool:
        """Whether the US market is open."""
        return "US" in self._open

    @market_open.setter
    def market_open(self, is_open: bool) -> None:
        self._set_open("US", is_open)

    def _set_open(self, market: str, is_open: bool) -> None:
        if is_open:
            self._open.add(market)
        else:
            self._open.discard(market)

    def _trading(self, symbol: str) -> bool:
        return self.market_of(symbol) in self._open

    # ── Installing in place of the network ───────────────────────────────

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Route every ``EClient`` network call used by Atlas to this broker."""
        replacements: dict[str, Callable[..., Any]] = {
            "connect": self._connect,
            "disconnect": self._disconnect,
            "isConnected": self._is_connected,
            "run": self._run,
            "serverVersion": lambda _client: 200,
            "reqCurrentTime": self._req_current_time,
            "reqPositions": self._req_positions,
            "reqAllOpenOrders": self._req_all_open_orders,
            "reqExecutions": self._req_executions,
            "reqContractDetails": self._req_contract_details,
            "reqMarketRule": self._req_market_rule,
            "reqHistoricalData": self._req_historical_data,
            "reqMktData": self._req_mkt_data,
            "cancelMktData": lambda _client, _req_id: None,
            "reqAccountUpdates": self._req_account_updates,
            "placeOrder": self._place_order,
            "cancelOrder": self._cancel_order,
            "reqGlobalCancel": self._global_cancel,
        }
        for name, handler in replacements.items():
            assert hasattr(EClient, name), f"EClient has no method {name}"
            monkeypatch.setattr(EClient, name, self._recorded(name, handler))

    def _recorded(self, name: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        quiet = name in {"isConnected", "run", "serverVersion"}

        def method(client: Any, *args: Any, **kwargs: Any) -> Any:
            if not quiet:
                self.calls.append(name)
            return handler(client, *args, **kwargs)

        return method

    # ── Connection ───────────────────────────────────────────────────────

    def _connect(self, client: Any, _host: str, _port: int, client_id: int) -> None:
        if self.faults.refuse_connections:
            return
        with self._lock:
            client.clientId = client_id
            self._clients[id(client)] = (client, queue.Queue())
            next_id = max([0, *self.orders]) + 1
        if self.account:
            self._send(client, "managedAccounts", self.account)
        self._send(client, "nextValidId", next_id)

    def _disconnect(self, client: Any) -> None:
        with self._lock:
            entry = self._clients.pop(id(client), None)
            self._account_subscribers.discard(id(client))
            self._position_subscribers.discard(id(client))
        if entry is not None:
            entry[1].put(None)

    def _is_connected(self, client: Any) -> bool:
        return id(client) in self._clients

    def _run(self, client: Any) -> None:
        entry = self._clients.get(id(client))
        if entry is None:
            return
        events = entry[1]
        while (callback := events.get()) is not None:
            callback()

    def drop_connection(self) -> None:
        """Cut every connection without warning, as a network failure would."""
        with self._lock:
            dropped = list(self._clients.values())
            self._clients.clear()
            self._account_subscribers.clear()
            self._position_subscribers.clear()
        for client, events in dropped:
            events.put(client.connectionClosed)
            events.put(None)

    def _send(self, client: Any, callback: str, *args: Any, **kwargs: Any) -> None:
        assert hasattr(EWrapper, callback), f"TWS never calls {callback}"
        entry = self._clients.get(id(client))
        if entry is not None:
            entry[1].put(lambda: getattr(client, callback)(*args, **kwargs))

    def _broadcast(self, callback: str, *args: Any, client_id: int | None = None) -> None:
        for client, _events in list(self._clients.values()):
            if client_id is None or client.clientId == client_id:
                for _ in range(self.faults.repeat_events):
                    self._send(client, callback, *args)

    # ── Requests ─────────────────────────────────────────────────────────

    def _req_current_time(self, client: Any) -> None:
        self._send(client, "currentTime", int(datetime.now(UTC).timestamp()))

    def _req_positions(self, client: Any) -> None:
        with self._lock:
            self._position_subscribers.add(id(client))
            self._send_positions(client)
            self._send(client, "positionEnd")
            self._send_positions(client)  # TWS repeats reports without being asked

    def _send_positions(self, client: Any, changed: str | None = None) -> None:
        for symbol, pos in self.positions.items():
            if symbol != changed and (changed is not None or pos.quantity == 0):
                continue
            contract = self._held_contract(symbol)
            self._send(client, "position", ACCOUNT, contract, Decimal(str(pos.quantity)), pos.avg_cost)
        if changed is None:
            for currency, amount in self.converted.items():
                self._send(client, "position", ACCOUNT, self._pair(currency), Decimal(str(amount)), 1.3)

    def _req_all_open_orders(self, client: Any) -> None:
        with self._lock:
            for order in self.orders.values():
                if order.working:
                    self._send(client, "openOrder", order.order_id, order.contract, order.order, self._state(order))
                    self._send(client, "orderStatus", *self._status_args(order))
            self._send(client, "openOrderEnd")

    def _req_executions(self, client: Any, req_id: int, _filter: Any) -> None:
        with self._lock:
            today = datetime.now(ET).date()
            for fill in self.fills:
                if fill.when.astimezone(ET).date() == today and fill.order.client_id in (client.clientId, _TWS):
                    self._send(client, "execDetails", req_id, fill.order.contract, self._execution(fill))
                    self._send(client, "commissionAndFeesReport", self._commission(fill))
            self._send(client, "execDetailsEnd", req_id)

    def _found(self, contract: Any) -> bool:
        """Whether IBKR knows the contract that is asked for. A London fund needs its listing exchange."""
        currency = self.listed_currency(contract.symbol)
        if contract.symbol in self.unknown_symbols:
            return False
        return currency is None or (contract.currency, contract.primaryExchange) == (currency, _LSE)

    def _unknown_contract(self, client: Any, req_id: int) -> None:
        self._send(client, "error", req_id, 0, 200, "No security definition has been found for the request")

    def _req_contract_details(self, client: Any, req_id: int, contract: Any) -> None:
        if not self._found(contract):
            self._unknown_contract(client, req_id)
            return
        market = self.market_of(contract.symbol)
        details = ContractDetails()
        details.contract = self.contract(contract.symbol)
        details.timeZoneId = _ZONES[market]
        details.liquidHours = self.liquid_hours(market=market)
        details.tradingHours = details.liquidHours
        details.minTick = 0.01 if market == "US" else 0.0001  # not the price step
        details.priceMagnifier = 1
        rule = self._rule_ids.setdefault(contract.symbol if market == "LONDON" else "", 26 + len(self._rule_ids))
        details.validExchanges = f"SMART,{details.contract.primaryExchange}"
        details.marketRuleIds = f"{rule},{rule}"
        self._send(client, "contractDetails", req_id, details)
        self._send(client, "contractDetailsEnd", req_id)

    def price_steps(self, symbol: str) -> list[tuple[float, float]]:
        """Lowest price of each range and its step."""
        if self.market_of(symbol) == "US":
            return _US_STEPS
        return _LONDON_STEPS.get(symbol, _OTHER_LONDON_STEPS)

    def _req_market_rule(self, client: Any, rule_id: int) -> None:
        (symbol,) = (symbol for symbol, known in self._rule_ids.items() if known == rule_id)
        if symbol in self.faults.no_market_rule:
            return
        increments = []
        for low, step in self.price_steps(symbol) if symbol else _US_STEPS:
            increment = PriceIncrement()
            increment.lowEdge, increment.increment = low, step
            increments.append(increment)
        self._send(client, "marketRule", rule_id, increments)

    def _req_historical_data(  # noqa: PLR0913 — ibapi signature
        self,
        client: Any,
        reqId: int,  # noqa: N803
        contract: Any,
        endDateTime: str,  # noqa: N803
        durationStr: str,  # noqa: N803
        barSizeSetting: str,  # noqa: N803
        whatToShow: str,  # noqa: N803
        useRTH: int,  # noqa: N803
        formatDate: int,  # noqa: N803
        keepUpToDate: bool,  # noqa: N803
        chartOptions: list[Any],  # noqa: N803
    ) -> None:
        if self.faults.ignore_history:
            return
        if contract.secType == "CASH":
            self._send_rates(client, reqId, contract, durationStr, barSizeSetting, whatToShow, formatDate)
            return
        if self.market_of(contract.symbol) == "LONDON" and not self._found(contract):
            self._unknown_contract(client, reqId)
            return
        if whatToShow == "SCHEDULE":
            market = self.market_of(contract.symbol)
            sessions = self._past_sessions(durationStr, market)
            self._send(client, "historicalSchedule", reqId, "", "", _ZONES[market], sessions)
            return
        rows = self.bars.get(contract.symbol)
        if not rows or barSizeSetting != "1 day":
            self._send(client, "error", reqId, 0, 162, "Historical Market Data Service error message: no data")
            return
        for day, open_, high, low, close, volume in rows:
            bar = BarData()
            bar.date = day.strftime("%Y%m%d")
            bar.open, bar.high, bar.low, bar.close = open_, high, low, close
            bar.volume = Decimal(str(volume))
            bar.wap = Decimal(str(close))
            bar.barCount = 100
            self._send(client, "historicalData", reqId, bar)
        self._send(client, "historicalDataEnd", reqId, "", "")

    def _send_rates(
        self, client: Any, req_id: int, contract: Any, duration: str, bar_size: str, what: str, format_date: int
    ) -> None:
        assert (contract.symbol, contract.currency, contract.exchange) == ("GBP", "USD", "IDEALPRO")
        assert what == "MIDPOINT"
        if self.pound_in_dollars is None:
            self._send(client, "error", req_id, 0, 162, "Historical Market Data Service error message: no data")
            return
        now = datetime.now(UTC)
        if bar_size == "1 day":
            count, unit = duration.split()
            days = int(count) * (365 if unit == "Y" else 1)
            past = [now.date() - timedelta(days=back) for back in range(days, 0, -1)]
            closes = [(f"{day:%Y%m%d}", self.past_pound_in_dollars.get(day, self.pound_in_dollars)) for day in past]
        else:
            assert (bar_size, format_date) == ("1 hour", 2)
            hour = now.replace(minute=0, second=0, microsecond=0)
            closes = [
                (str(int((hour - timedelta(hours=back)).timestamp())), self.pound_in_dollars)
                for back in range(3, -1, -1)
            ]
        for stamp, rate in closes:
            bar = BarData()
            bar.date = stamp
            bar.open = bar.high = bar.low = bar.close = rate
            bar.volume = bar.wap = Decimal(-1)
            bar.barCount = -1
            self._send(client, "historicalData", req_id, bar)
        self._send(client, "historicalDataEnd", req_id, "", "")

    def _past_sessions(self, duration: str, market: str) -> list[HistoricalSession]:
        count, unit = duration.split()
        assert unit == "Y" or int(count) <= 365, f"IBKR refuses a duration of {duration}"
        days = int(count) * (365 if unit == "Y" else 1)
        today = datetime.now(ZoneInfo(_ZONES[market])).date()
        opens, closes, _half = _HOURS[market]
        sessions = []
        for back in range(days, -1, -1):
            day = today - timedelta(days=back)
            if self.trades_on(day, market):
                session = HistoricalSession()
                session.refDate = day.strftime("%Y%m%d")
                session.startDateTime = f"{day:%Y%m%d}-{opens[:2]}:{opens[2:]}:00"
                session.endDateTime = f"{day:%Y%m%d}-{closes[:2]}:{closes[2:]}:00"
                sessions.append(session)
        return sessions

    def trades_on(self, day: date, market: str = "US") -> bool:
        """Whether the market opens on *day*."""
        holidays = self.holidays if market == "US" else self.london_holidays
        return day.weekday() < 5 and day not in holidays  # up to Friday

    def _req_mkt_data(self, client: Any, req_id: int, *_args: Any) -> None:
        self._send(client, "error", req_id, 0, 10089, "Requested market data requires additional subscription for API.")

    def _req_account_updates(self, client: Any, subscribe: bool, _account: str) -> None:
        with self._lock:
            if subscribe:
                self._account_subscribers.add(id(client))
                self._send_portfolio(client)
            else:
                self._account_subscribers.discard(id(client))

    def _held_contract(self, symbol: str) -> Contract:
        contract = self.contract(symbol)
        contract.currency = self.position_currencies.get(symbol, contract.currency)
        return contract

    def _pair(self, currency: str) -> Contract:
        contract = Contract()
        contract.symbol, contract.secType, contract.currency = currency, "CASH", "USD"
        return contract

    def _send_portfolio(self, client: Any) -> None:
        if not self.faults.no_account_values:
            self._send(
                client, "updateAccountValue", "NetLiquidation", str(self.net_liquidation), self.base_currency, ACCOUNT
            )
            for currency, amount in self.cash.items():
                self._send(client, "updateAccountValue", "CashBalance", str(amount), currency, ACCOUNT)
            for key, amount in self.margin.items():
                self._send(client, "updateAccountValue", key, str(amount), self.base_currency, ACCOUNT)
        for symbol, pos in self.positions.items():
            price = self.prices.get(symbol, pos.avg_cost)
            self._send(
                client,
                "updatePortfolio",
                self._held_contract(symbol),
                Decimal(str(pos.quantity)),
                price,
                price * pos.quantity,
                pos.avg_cost,
                (price - pos.avg_cost) * pos.quantity,
                0.0,
                ACCOUNT,
            )
        self._send(client, "accountDownloadEnd", ACCOUNT)

    def send_marks(self) -> None:
        """Report current portfolio marks, as TWS does every few minutes."""
        with self._lock:
            for key in list(self._account_subscribers):
                self._send_portfolio(self._clients[key][0])

    # ── Orders ───────────────────────────────────────────────────────────

    def _place_order(self, client: Any, order_id: int, contract: Any, order: Any) -> None:
        with self._lock:
            if self.faults.reject_orders is not None:
                code, text = self.faults.reject_orders
                self._send(client, "error", order_id, 0, code, text)
                return
            if (refusal := self._refusal(contract, order)) is not None:
                self.rejected.append((str(contract.symbol), refusal[0]))
                self._send(client, "error", order_id, 0, *refusal)
                return
            existing = self.orders.get(order_id)
            if existing is not None:
                self._modify(client, existing, order)
                return
            group = order.ocaGroup
            if group and any(o.order.ocaGroup == group and o.status == "Filled" for o in self.orders.values()):
                self._send(client, "error", order_id, 0, 201, "Order rejected - reason:OCA group is already filled")
                return
            new = SimOrder(order_id, client.clientId, next(self._perm_ids), copy(contract), copy(order))
            new.order.orderId = order_id
            self.orders[order_id] = new
            self.sent.append(new)
            if not order.transmit:
                new.status = "Inactive"
                self._held_back[order_id] = new
                return
            family = [*self._family(new), new]
            for member in family:
                self._held_back.pop(member.order_id, None)
                member.status = "PreSubmitted" if self._is_dormant(member) else "Submitted"
                self._report(member)
            for symbol in {m.symbol for m in family}:
                if self._trading(symbol):
                    self._match(symbol)

    def _refusal(self, contract: Any, order: Any) -> tuple[int, str] | None:
        """Why IBKR does not take an order: its contract, its auction or its price."""
        symbol = str(contract.symbol)
        market = self.market_of(symbol)
        if market == "LONDON" and not self._found(contract):
            return 200, "No security definition has been found for the request"
        if order.tif == "OPG" and market != "US":
            return 201, "Order rejected - reason:OPG orders are not accepted by this exchange"
        if order.tif == "AUC":
            return 202, "Order Canceled - reason:No auction exchange available and not able to simulate"
        prices = {"LMT": [order.lmtPrice], "STP": [order.auxPrice], "STP LMT": [order.auxPrice, order.lmtPrice]}
        if not all(self.is_price_step(symbol, price) for price in prices.get(order.orderType, [])):
            return 110, "The price does not conform to the minimum price variation for this contract."
        return None

    def is_price_step(self, symbol: str, price: float) -> bool:
        value = Decimal(str(price))
        step = next(step for low, step in reversed(self.price_steps(symbol)) if value >= Decimal(str(low)))
        return value % Decimal(str(step)) == 0

    def _modify(self, client: Any, existing: SimOrder, order: Any) -> None:
        """The same order ID again changes the order, if the same client sends it and it still works."""
        same = (existing.client_id, existing.order.action, existing.order.orderType)
        if same != (client.clientId, order.action, order.orderType):
            self._send(client, "error", existing.order_id, 0, 103, "Duplicate order id")
        elif not existing.working:
            self._send(client, "error", existing.order_id, 0, 104, "Cannot modify a filled order.")
        else:
            existing.order = copy(order)
            existing.order.orderId = existing.order_id
            self.moved_limits.append((existing.symbol, order.lmtPrice))
            self._report(existing)
            if self._trading(existing.symbol):
                self._match(existing.symbol)

    def _family(self, order: SimOrder) -> list[SimOrder]:
        """Held-back orders released when *order* is transmitted: its parent and siblings."""
        parent = order.order.parentId
        return [o for o in self._held_back.values() if parent and (parent in (o.order_id, o.order.parentId))]

    def _is_dormant(self, order: SimOrder) -> bool:
        """A child order sleeps until its parent has filled. Opening orders wait for the auction."""
        parent = self.orders.get(order.order.parentId) if order.order.parentId else None
        if parent is not None and parent.filled <= 0:
            return True
        return order.is_opening or not self._trading(order.symbol)

    def _cancel_order(self, _client: Any, order_id: int, _cancel: Any) -> None:
        with self._lock:
            order = self.orders.get(order_id)
            if order is None or not (order.working or order_id in self._held_back):
                if order is None:
                    code, text = 10147, f"OrderId {order_id} that needs to be cancelled is not found."
                else:
                    code = 10148
                    text = f"OrderId {order_id} that needs to be cancelled cannot be cancelled, state: {order.status}."
                self._broadcast("error", order_id, 0, code, text)
                return
            if self.faults.ignore_cancels:
                return
            if self.faults.fill_when_cancelled:
                # The market got there first, so the cancel comes too late.
                self._fill(order, order.remaining, float(order.order.auxPrice))
                self._cancel_order(_client, order_id, _cancel)
                return
            self._cancel(order)

    def _global_cancel(self, _client: Any, _cancel: Any) -> None:
        with self._lock:
            if not self.faults.ignore_cancels:
                for order in list(self.orders.values()):
                    if order.working and order.order.orderType == "STP" and self.faults.fill_when_cancelled:
                        self._fill(order, order.remaining, float(order.order.auxPrice))
                    if order.working:
                        self._cancel(order)

    def _cancel(self, order: SimOrder) -> None:
        if order.status in {"Cancelled", "Filled"}:
            return
        order.status = "Cancelled"
        self._held_back.pop(order.order_id, None)
        self._broadcast("error", order.order_id, 0, 202, "Order Canceled - reason:", client_id=order.client_id)
        self._report(order)
        for child in self.orders.values():
            if child.order.parentId == order.order_id and child.working and order.filled <= 0:
                self._cancel(child)

    def cancel_as_broker(self, order_id: int) -> None:
        """Cancel an order from the broker's side."""
        with self._lock:
            self._cancel(self.orders[order_id])

    # ── Market ───────────────────────────────────────────────────────────

    def open_market(self, market: str = "US", **prices: float) -> None:
        """Run the opening auction of *market* at *prices*, then start normal trading there."""
        with self._lock:
            self.prices.update(prices)
            self.send_marks()  # so that an order sent after a cancel below uses the new price
            self._auction(market)
            self._set_open(market, True)
            for order in self.orders.values():
                if order.working and not self._is_dormant(order) and order.status == "PreSubmitted":
                    order.status = "Submitted"
                    self._report(order)
            for symbol in list(self.prices):
                if self._trading(symbol):
                    self._match(symbol)
            self.send_marks()

    def _auction(self, market: str) -> None:
        """Fill or cancel what is only for the opening of *market*."""
        waiting = [o for o in self.orders.values() if o.working and o.is_opening and self.market_of(o.symbol) == market]
        for order in waiting:
            if self.faults.auction_ignores:
                continue
            if self.faults.auction_cancels:
                self._cancel(order)
                continue
            price = self.prices[order.symbol]
            if order.order.orderType == "MKT" or self._limit_ok(order, price):
                self._fill(order, order.remaining, price)
            else:
                self._cancel(order)

    def trade(self, symbol: str, price: float) -> None:
        """Move *symbol* to *price*, filling whatever that triggers."""
        with self._lock:
            self.prices[symbol] = price
            if self._trading(symbol):
                self._match(symbol)
            self.send_marks()

    def close_market(self, market: str = "US") -> None:
        """End the session of *market*. Its day orders expire."""
        with self._lock:
            self._set_open(market, False)
            for order in list(self.orders.values()):
                day_order = order.order.tif == "DAY" and not order.order.parentId
                if order.working and day_order and self.market_of(order.symbol) == market:
                    self._cancel(order)

    def fill(self, order_id: int, shares: float, price: float) -> SimFill:
        """Fill part of an order directly, for tests of partial fills."""
        with self._lock:
            return self._fill(self.orders[order_id], shares, price)

    @staticmethod
    def _limit_ok(order: SimOrder, price: float) -> bool:
        limit = float(order.order.lmtPrice)
        return price <= limit if order.sign > 0 else price >= limit

    def _match(self, symbol: str) -> None:
        price = self.prices.get(symbol)
        if price is None:
            return
        for order in list(self.orders.values()):
            if order.symbol != symbol or not order.working or self._is_dormant(order):
                continue
            kind = order.order.orderType
            shares = order.remaining
            if kind in ("STP", "STP LMT"):
                stop = float(order.order.auxPrice)
                order.triggered |= price >= stop if order.sign > 0 else price <= stop
                triggered = order.triggered and (kind == "STP" or self._limit_ok(order, price))
            elif kind == "LMT":
                triggered = self._limit_ok(order, price)
            else:
                if self.faults.market_order_fills is not None:
                    shares = min(shares, self.faults.market_order_fills - order.filled)
                triggered = shares > 0
            if triggered:
                self._fill(order, shares, price)

    def _fill(self, order: SimOrder, shares: float, price: float) -> SimFill:
        assert 0 < shares <= order.remaining, f"cannot fill {shares} of {order.remaining}"
        order.filled += shares
        order.notional += shares * price
        order.last_price = price
        order.status = "Filled" if order.remaining == 0 else "Submitted"
        self._book(order.symbol, order.sign * shares, price)
        fill = SimFill(
            exec_id=f"0000e0d5.{next(self._exec_ids):08x}.01.01",
            order=order,
            shares=shares,
            price=price,
            cum_qty=order.filled,
            avg_price=order.notional / order.filled,
            when=datetime.now(UTC),
        )
        self.fills.append(fill)
        for key in self._position_subscribers:
            self._send_positions(self._clients[key][0], order.symbol)
        self._broadcast("execDetails", -1, order.contract, self._execution(fill), client_id=order.client_id)
        self._report(order)
        self._broadcast("commissionAndFeesReport", self._commission(fill), client_id=order.client_id)
        self._after_fill(order)
        return fill

    def trade_outside(self, symbol: str, change: float, price: float, *, reported: bool = True) -> None:
        """Somebody trades in TWS, or the position changes in another way. IBKR may no longer report the execution."""
        with self._lock:
            self._book(symbol, change, price)
            order = Order()
            order.action, order.totalQuantity, order.orderType = "BUY" if change > 0 else "SELL", abs(change), "MKT"
            if reported:
                self.fills.append(
                    SimFill(
                        exec_id=f"0000e0d5.{next(self._exec_ids):08x}.01.01",
                        order=SimOrder(0, _TWS, next(self._perm_ids), self.contract(symbol), order),
                        shares=abs(change),
                        price=price,
                        cum_qty=abs(change),
                        avg_price=price,
                        when=datetime.now(UTC),
                    )
                )
            for key in self._position_subscribers:
                self._send_positions(self._clients[key][0], symbol)

    def _after_fill(self, order: SimOrder) -> None:
        for other in list(self.orders.values()):
            if other is order or not other.working:
                continue
            child = other.order.parentId == order.order_id and other.status == "PreSubmitted"
            if child and self._trading(other.symbol):
                other.status = "Submitted"
                self._report(other)
            same_bracket = bool(order.order.parentId) and other.order.parentId == order.order.parentId
            same_group = bool(order.order.ocaGroup) and other.order.ocaGroup == order.order.ocaGroup
            if order.remaining == 0 and (same_bracket or same_group):
                self._cancel(other)

    def _book(self, symbol: str, change: float, price: float) -> None:
        pos = self.positions.setdefault(symbol, SimPosition())
        new_quantity = pos.quantity + change
        if pos.quantity == 0 or (pos.quantity > 0) != (new_quantity > 0):
            pos.avg_cost = price
        elif abs(new_quantity) > abs(pos.quantity):
            pos.avg_cost = (pos.avg_cost * abs(pos.quantity) + price * abs(change)) / abs(new_quantity)
        pos.quantity = new_quantity
        if new_quantity == 0:
            pos.avg_cost = 0.0

    # ── Callback payloads ────────────────────────────────────────────────

    def _report(self, order: SimOrder) -> None:
        if order.status == "Inactive" or self.faults.drop_order_status:
            return
        self._broadcast("orderStatus", *self._status_args(order), client_id=order.client_id)

    @staticmethod
    def _status_args(order: SimOrder) -> tuple[Any, ...]:
        average = order.notional / order.filled if order.filled else 0.0
        return (
            order.order_id,
            order.status,
            Decimal(str(order.filled)),
            Decimal(str(order.remaining)),
            average,
            order.perm_id,
            int(order.order.parentId),
            order.last_price,
            order.client_id,
            "",
            0.0,
        )

    @staticmethod
    def _state(order: SimOrder) -> OrderState:
        state = OrderState()
        state.status = order.status
        return state

    @staticmethod
    def _execution(fill: SimFill) -> Execution:
        execution = Execution()
        execution.execId = fill.exec_id
        execution.time = fill.when.astimezone(ET).strftime("%Y%m%d %H:%M:%S US/Eastern")
        execution.acctNumber = ACCOUNT
        execution.exchange = _LSE if fill.order.contract.primaryExchange == _LSE else "ISLAND"
        execution.side = "BOT" if fill.order.sign > 0 else "SLD"
        execution.shares = Decimal(str(fill.shares))
        execution.price = fill.price
        execution.permId = fill.order.perm_id
        execution.clientId = fill.order.client_id
        execution.orderId = fill.order.order_id
        execution.cumQty = Decimal(str(fill.cum_qty))
        execution.avgPrice = fill.avg_price
        return execution

    @staticmethod
    def _commission(fill: SimFill) -> CommissionAndFeesReport:
        report = CommissionAndFeesReport()
        report.execId = fill.exec_id
        report.commissionAndFees = fill.commission
        report.currency = fill.order.contract.currency
        report.realizedPNL = UNSET_DOUBLE
        return report

    # ── Reference data ───────────────────────────────────────────────────

    def contract(self, symbol: str) -> Contract:
        """The broker's full contract for *symbol*."""
        currency = self.listed_currency(symbol)
        contract = Contract()
        contract.symbol = symbol
        contract.secType = "STK"
        contract.exchange = "SMART"
        contract.primaryExchange = "NASDAQ" if currency is None else _LSE
        contract.currency = currency or "USD"
        contract.conId = self._con_ids.setdefault(symbol, 1000 + len(self._con_ids))
        return contract

    def liquid_hours(self, days: int = 7, market: str = "US") -> str:
        """Regular hours from today, in the format TWS uses."""
        parts: list[str] = []
        today = datetime.now(ZoneInfo(_ZONES[market])).date()
        opens, closes, half = _HOURS[market]
        half_days = self.half_days if market == "US" else self.london_half_days
        for offset in range(days):
            day = today + timedelta(days=offset)
            stamp = day.strftime("%Y%m%d")
            if not self.trades_on(day, market):
                parts.append(f"{stamp}:CLOSED")
            else:
                parts.append(f"{stamp}:{opens}-{stamp}:{half if day in half_days else closes}")
        return ";".join(parts)

    def add_history(self, symbol: str, closes: list[float], last: date, opens: dict[date, float] | None = None) -> None:
        """Give *symbol* one daily bar per close, ending on *last*, skipping weekends and holidays of its market.

        A bar opens at its close and spans 1% around it, unless *opens* has the
        price that its day opened at.
        """
        rows = []
        day = last
        for close in reversed(closes):
            while not self.trades_on(day, self.market_of(symbol)):
                day -= timedelta(days=1)
            opened = (opens or {}).get(day)
            if opened is None:
                rows.append((day, close, close * 1.01, close * 0.99, close, 1_000_000.0))
            else:
                rows.append((day, opened, max(opened, close) + 0.1, min(opened, close) - 0.1, close, 1_000_000.0))
            day -= timedelta(days=1)
        self.bars[symbol] = rows[::-1]
        self.prices.setdefault(symbol, closes[-1])

    def set_bar(self, symbol: str, day: date, *prices: float) -> None:
        """Replace the open, high, low and close of one day."""
        self.bars[symbol] = [(day, *prices, row[5]) if row[0] == day else row for row in self.bars[symbol]]

    # ── What tests assert on ─────────────────────────────────────────────

    def position(self, symbol: str) -> float:
        """Shares held at the broker, signed."""
        pos = self.positions.get(symbol)
        return pos.quantity if pos else 0.0

    def working_orders(self, symbol: str | None = None) -> list[SimOrder]:
        """Orders the broker is still working, including dormant children."""
        return [o for o in self.orders.values() if o.working and (symbol is None or o.symbol == symbol)]

    def worst_case_positions(self, symbol: str) -> tuple[float, float]:
        """Lowest and highest position the working orders could still produce.

        Children of an unfilled parent are left out, because they sleep until it
        fills. Orders in one bracket or group count once, because one fill
        cancels the rest.
        """
        low = high = self.position(symbol)
        groups: dict[str, list[SimOrder]] = {}
        for order in self.working_orders(symbol):
            parent = self.orders.get(order.order.parentId)
            if parent is not None and parent.working and parent.filled == 0:
                continue
            key = f"p{order.order.parentId}" if order.order.parentId else order.order.ocaGroup or f"o{order.order_id}"
            groups.setdefault(key, []).append(order)
        for group in groups.values():
            changes = [o.sign * o.remaining for o in group]
            low += min(0.0, *changes)
            high += max(0.0, *changes)
        return low, high
