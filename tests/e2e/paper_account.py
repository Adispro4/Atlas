"""A second connection to paper TWS, to look at the account beside Atlas."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.order_cancel import OrderCancel
from ibapi.wrapper import EWrapper


if TYPE_CHECKING:
    from collections.abc import Callable

CLIENT_ID = 88
"""Not used by Atlas or by the other live tests."""

_TIMEOUT_SECONDS = 15.0

_ORDER_ID_GAP = 500
"""TWS refuses an order ID that another client used, and Atlas counts up from the same number."""


@dataclass(frozen=True)
class OpenOrder:
    """An order that is working on the account, of any API client."""

    client_id: int
    order_id: int
    symbol: str
    action: str
    kind: str
    quantity: float
    tif: str


def stock(symbol: str) -> Contract:
    """A US stock or ETF."""
    contract = Contract()
    contract.symbol, contract.secType, contract.exchange, contract.currency = symbol, "STK", "SMART", "USD"
    return contract


class PaperAccount(EWrapper, EClient):  # type: ignore[misc]
    """Reads and trades the paper account. Refuses any other account."""

    def __init__(self, host: str, port: int) -> None:
        EClient.__init__(self, self)
        self._ready = threading.Event()
        self._accounts_known = threading.Event()
        self._done = threading.Event()
        self._accounts: list[str] = []
        self._positions: dict[str, float] = {}
        self._orders: list[OpenOrder] = []
        self._closes: list[float] = []
        self._next_order_id = 0
        self.connect(host, port, CLIENT_ID)
        threading.Thread(target=self.run, daemon=True).start()
        # TWS sends the account list and the next order ID in no fixed order.
        if not (self._ready.wait(_TIMEOUT_SECONDS) and self._accounts_known.wait(_TIMEOUT_SECONDS)):
            self.disconnect()
            msg = "TWS did not answer"
            raise ConnectionError(msg)
        if not all(account.startswith(("DU", "DF")) for account in self._accounts):
            self.disconnect()
            msg = "not a paper account"
            raise PermissionError(msg)

    # ── What TWS sends ───────────────────────────────────────────────────

    def managedAccounts(self, accountsList: str) -> None:  # noqa: N802, N803
        self._accounts = [account for account in accountsList.split(",") if account]
        self._accounts_known.set()

    def nextValidId(self, orderId: int) -> None:  # noqa: N802, N803
        self._next_order_id = orderId + _ORDER_ID_GAP
        self._ready.set()

    def position(self, account: str, contract: Any, position: Any, avgCost: float) -> None:  # noqa: N803
        if position:
            self._positions[contract.symbol] = float(position)

    def positionEnd(self) -> None:  # noqa: N802
        self._done.set()

    def openOrder(self, orderId: int, contract: Any, order: Any, orderState: Any) -> None:  # noqa: N802, N803
        self._orders.append(
            OpenOrder(
                order.clientId,
                orderId,
                contract.symbol,
                order.action,
                order.orderType,
                float(order.totalQuantity),
                order.tif,
            )
        )

    def openOrderEnd(self) -> None:  # noqa: N802
        self._done.set()

    def historicalData(self, reqId: int, bar: Any) -> None:  # noqa: N802, N803
        self._closes.append(float(bar.close))

    def historicalDataEnd(self, reqId: int, start: str, end: str) -> None:  # noqa: N802, N803
        self._done.set()

    # ── What tests ask ───────────────────────────────────────────────────

    def _ask(self, request: Callable[[], None], what: str) -> None:
        self._done.clear()
        request()
        if not self._done.wait(_TIMEOUT_SECONDS):
            msg = f"TWS did not send {what}"
            raise TimeoutError(msg)

    def positions(self) -> dict[str, float]:
        """Every position of the account."""
        self._positions = {}
        self._ask(self.reqPositions, "the positions")
        self.cancelPositions()
        return self._positions

    def open_orders(self) -> list[OpenOrder]:
        """Every working order of the account."""
        self._orders = []
        self._ask(self.reqAllOpenOrders, "the open orders")
        return self._orders

    def price(self, symbol: str) -> float:
        """Newest price, which can be 15 minutes old."""
        self._closes = []
        self._ask(
            lambda: self.reqHistoricalData(1, stock(symbol), "", "2 D", "1 day", "TRADES", 1, 2, False, []),
            f"the price of {symbol}",
        )
        return self._closes[-1]

    def trade(self, symbol: str, quantity: float) -> None:
        """Buy or sell at up to 2% beyond the newest price."""
        order = Order()
        order.action, order.totalQuantity = ("BUY" if quantity > 0 else "SELL"), abs(quantity)
        order.orderType, order.tif = "LMT", "DAY"
        order.lmtPrice = round(self.price(symbol) * (1.02 if quantity > 0 else 0.98), 2)
        self.placeOrder(self._next_order_id, stock(symbol), order)
        self._next_order_id += 1

    def until(self, condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
        """Wait for *condition*, asking the account again each second."""
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                msg = f"timed out waiting for: {what}"
                raise AssertionError(msg)
            time.sleep(1)

    def clean_up(self) -> None:
        """Cancel every order and close every position. Only for an account that was empty before the test."""
        self.reqGlobalCancel(OrderCancel())
        self.until(lambda: not self.open_orders(), "every order to be cancelled")
        for symbol, quantity in self.positions().items():
            self.trade(symbol, -quantity)
        self.until(lambda: not self.positions(), "every position to be closed")
