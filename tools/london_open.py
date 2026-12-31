"""Test how paper TWS treats orders sent before the London open. One attempt a day.

It answers what the London ETF plan (``docs/specs/london-etfs/spec.md``) leaves
open: may the account buy the funds, does a day order take part in the opening
auction, how does an at-auction order fill, and what does it cost.

``check`` asks TWS what each order would cost and places none. It runs at any time::

    python -m tools.london_open check --log check.jsonl

``run`` starts between 07:00 and 07:47 in London. It buys one CSPX with a day
order and one VUAG with an at-auction order, sells both after the open, and
ends by 08:20::

    python -m tools.london_open run --log run.jsonl

It refuses any account that is not a paper account, and touches only its own
orders. Exit code 0 means that it holds nothing at the end.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as clock
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import yaml
from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.order_cancel import OrderCancel
from tests.e2e.paper_account import PaperAccount


if TYPE_CHECKING:
    from collections.abc import Callable

_LONDON = ZoneInfo("Europe/London")
_FIRST_START, _LAST_START = clock(7, 0), clock(7, 47)
_OPEN, _GIVE_UP_BUYING = clock(8, 0), clock(8, 10)
_BUY_THROUGH = Decimal("1.02")
_SELL_THROUGH = (Decimal("0.99"), Decimal("0.97"), Decimal("0.95"))
_ENDED = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
_CONFIG = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
_WAIT_SECONDS = 20.0
_TODAY_REQUEST = 9003
_SATURDAY = 5
_SELL_SECONDS = 60.0


@dataclass
class Fund:
    """A fund to test, and the order that buys it."""

    symbol: str
    currency: str
    order_type: str
    tif: str
    contract: Any = None
    close: Decimal = Decimal(0)
    steps: list[tuple[Decimal, Decimal]] = field(default_factory=list)

    def rounded(self, price: Decimal, *, up: bool) -> Decimal:
        """*price* on a valid price step."""
        step = [size for edge, size in self.steps if edge <= price][-1]
        return (price / step).to_integral_value(ROUND_CEILING if up else ROUND_FLOOR) * step


def funds() -> list[Fund]:
    """One order type each."""
    return [Fund("CSPX", "USD", "LMT", "DAY"), Fund("VUAG", "GBP", "MTL", "AUC")]


class LondonAccount(PaperAccount):
    """The paper account, with everything that TWS says written to a file."""

    def __init__(self, host: str, port: int, log: IO[str]) -> None:
        self._log = log
        self._log_lock = threading.Lock()
        self.status: dict[int, str] = {}
        self.filled: dict[int, Decimal] = {}
        self.fill_price: dict[int, Decimal] = {}
        self.what_if: dict[int, Any] = {}
        self.refused: dict[int, str] = {}
        self._details: list[Any] = []
        self._increments: list[Any] = []
        self._bars: list[str] = []
        super().__init__(host, port)

    def say(self, what: str, **facts: Any) -> None:
        """Print one line and write it to the log file."""
        line = json.dumps({"time": datetime.now(_LONDON).isoformat(), "what": what, **facts}, default=str)
        with self._log_lock:
            print(line, flush=True)
            self._log.write(line + "\n")
            self._log.flush()

    # ── What TWS sends ───────────────────────────────────────────────────

    def error(
        self,
        reqId: int,  # noqa: N803
        errorTime: int,  # noqa: ARG002, N803
        errorCode: int,  # noqa: N803
        errorString: str,  # noqa: N803
        advancedOrderRejectJson: str = "",  # noqa: N803
    ) -> None:
        self.say("message", id=reqId, code=errorCode, text=errorString, more=advancedOrderRejectJson)
        if reqId in self.status and errorCode in {103, 110, 200, 201, 203, 321, 387}:
            self.refused[reqId] = f"{errorCode} {errorString}"

    def contractDetails(self, reqId: int, contractDetails: Any) -> None:  # noqa: ARG002, N802, N803
        self._details.append(contractDetails)

    def contractDetailsEnd(self, reqId: int) -> None:  # noqa: ARG002, N802, N803
        self._done.set()

    def marketRule(self, marketRuleId: int, priceIncrements: Any) -> None:  # noqa: ARG002, N802, N803
        self._increments = list(priceIncrements)
        self._done.set()

    def openOrder(self, orderId: int, contract: Any, order: Any, orderState: Any) -> None:  # noqa: N802, N803
        super().openOrder(orderId, contract, order, orderState)
        if order.whatIf:
            self.what_if[orderId] = orderState
        elif orderId in self.status:
            self.say(
                "order",
                id=orderId,
                symbol=contract.symbol,
                action=order.action,
                kind=order.orderType,
                tif=order.tif,
                limit=order.lmtPrice,
                status=orderState.status,
            )

    def orderStatus(  # noqa: N802, PLR0913
        self,
        orderId: int,  # noqa: N803
        status: str,
        filled: Decimal,
        remaining: Decimal,
        avgFillPrice: float,  # noqa: N803
        permId: int,  # noqa: ARG002, N803
        parentId: int,  # noqa: ARG002, N803
        lastFillPrice: float,  # noqa: ARG002, N803
        clientId: int,  # noqa: ARG002, N803
        whyHeld: str,  # noqa: N803
        mktCapPrice: float,  # noqa: ARG002, N803
    ) -> None:
        if orderId not in self.status:
            return
        self.say(
            "status",
            id=orderId,
            status=status,
            filled=filled,
            remaining=remaining,
            average=avgFillPrice,
            held=whyHeld,
        )
        self.filled[orderId] = max(self.filled[orderId], Decimal(filled))
        self.status[orderId] = status

    def execDetails(self, reqId: int, contract: Any, execution: Any) -> None:  # noqa: ARG002, N802, N803
        if execution.orderId not in self.status:
            return
        self.say(
            "fill",
            id=execution.orderId,
            symbol=contract.symbol,
            side=execution.side,
            quantity=execution.shares,
            price=execution.price,
            exchange=execution.exchange,
            broker_time=execution.time,
            liquidity=execution.lastLiquidity,
        )
        self.fill_price[execution.orderId] = Decimal(str(execution.price))
        self.filled[execution.orderId] = max(self.filled[execution.orderId], Decimal(execution.cumQty))

    def commissionAndFeesReport(self, commissionAndFeesReport: Any) -> None:  # noqa: N802, N803
        report = commissionAndFeesReport
        self.say("commission", amount=report.commissionAndFees, currency=report.currency)

    # ── What the test asks ───────────────────────────────────────────────

    def look_up(self, fund: Fund) -> None:
        """Fill in the contract, last close and price steps of *fund*."""
        wanted = Contract()
        wanted.symbol, wanted.secType, wanted.exchange = fund.symbol, "STK", "SMART"
        wanted.currency, wanted.primaryExchange = fund.currency, "LSEETF"
        self._details = []
        self._ask(lambda: self.reqContractDetails(9001, wanted), f"the contract of {fund.symbol}")
        (details,) = self._details
        fund.contract = details.contract
        rule = dict(zip(details.validExchanges.split(","), details.marketRuleIds.split(","), strict=True))["SMART"]
        self._ask(lambda: self.reqMarketRule(int(rule)), f"the price steps of {fund.symbol}")
        fund.steps = sorted((Decimal(str(i.lowEdge)), Decimal(str(i.increment))) for i in self._increments)
        self._closes = []
        self._ask(
            lambda: self.reqHistoricalData(9002, fund.contract, "", "5 D", "1 day", "TRADES", 1, 1, False, []),
            f"the last close of {fund.symbol}",
        )
        fund.close = Decimal(str(self._closes[-1]))
        self.say(
            "contract",
            symbol=fund.symbol,
            con_id=fund.contract.conId,
            currency=fund.contract.currency,
            hours=details.liquidHours,
            time_zone=details.timeZoneId,
            order_types=details.orderTypes,
            rule=rule,
            steps=fund.steps,
            last_close=fund.close,
        )

    def first_bars(self, fund: Fund) -> None:
        """Write down the first minutes of today, to compare the fills with."""
        self._closes = []
        self._bars = []
        self._ask(
            lambda: self.reqHistoricalData(
                _TODAY_REQUEST, fund.contract, "", "3600 S", "1 min", "TRADES", 1, 1, False, []
            ),
            f"today's bars of {fund.symbol}",
        )
        self.say("first bars", symbol=fund.symbol, bars=self._bars[:15])

    def historicalData(self, reqId: int, bar: Any) -> None:  # noqa: N802, N803
        super().historicalData(reqId, bar)
        if reqId == _TODAY_REQUEST:
            self._bars.append(f"{bar.date} open {bar.open} high {bar.high} low {bar.low} volume {bar.volume}")

    def send(self, fund: Fund, action: str, quantity: Decimal, limit: Decimal, **changes: Any) -> int:
        """Send a day limit order, or whatever *changes* make of it. Returns its ID."""
        order = Order()
        order.action, order.totalQuantity, order.orderType, order.tif = action, quantity, "LMT", "DAY"
        order.lmtPrice = float(limit)
        for name, value in changes.items():
            setattr(order, name, value)
        order_id = self._next_order_id
        self._next_order_id += 1
        self.status[order_id], self.filled[order_id] = "sent", Decimal(0)
        self.say("send", id=order_id, symbol=fund.symbol, action=action, quantity=quantity, limit=limit, **changes)
        self.placeOrder(order_id, fund.contract, order)
        return order_id

    def buy(self, fund: Fund, **changes: Any) -> int:
        """Send the order that *fund* tests, at up to 2% above the last close."""
        limit = fund.rounded(fund.close * _BUY_THROUGH, up=False)
        return self.send(fund, "BUY", Decimal(1), limit, **{"orderType": fund.order_type, "tif": fund.tif, **changes})

    def over(self, order_id: int) -> bool:
        """Whether an order can no longer fill."""
        return order_id in self.refused or self.status[order_id] in _ENDED or self.filled[order_id] >= 1

    def cancel(self, order_id: int) -> None:
        """Cancel an order and wait until that is certain."""
        if not self.over(order_id):
            self.say("cancel", id=order_id)
            self.cancelOrder(order_id, OrderCancel())
            if not wait(lambda: self.over(order_id), _WAIT_SECONDS):
                self.say("WARNING", text=f"the cancel of order {order_id} was not confirmed")


def wait(condition: Callable[[], bool], seconds: float) -> bool:
    """Wait up to *seconds* for *condition*. Returns whether it came true."""
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.2)
    return True


def london_now() -> datetime:
    """The time in London."""
    return datetime.now(_LONDON)


def check(account: LondonAccount) -> bool:
    """Ask what each buy order would cost, without placing it."""
    good = True
    for fund in funds():
        account.look_up(fund)
        order_id = account.buy(fund, whatIf=True)
        wait(lambda sent=order_id: sent in account.what_if or sent in account.refused, _WAIT_SECONDS)
        state = account.what_if.get(order_id)
        account.say(
            "what if",
            symbol=fund.symbol,
            answer="none" if state is None else {name: value for name, value in vars(state).items() if value},
            refused=account.refused.get(order_id),
        )
        good = good and state is not None and order_id not in account.refused
    return good


def sell(account: LondonAccount, fund: Fund, bought: int) -> bool:
    """Sell what order *bought* filled, further below its price with each attempt."""
    left = account.filled[bought]
    price = account.fill_price.get(bought, fund.close)
    for attempt, through in enumerate(_SELL_THROUGH, start=1):
        order_id = account.send(fund, "SELL", left, fund.rounded(price * through, up=False))
        if wait(lambda sent=order_id: account.over(sent), _SELL_SECONDS) and account.filled[order_id] >= left:
            return True
        if attempt < len(_SELL_THROUGH):
            account.cancel(order_id)
            if account.filled[order_id] >= left:
                return True
            if account.status[order_id] not in _ENDED and order_id not in account.refused:
                break  # still working: a second order could sell twice
    account.say("WARNING", text=f"{fund.symbol} is not sold. The last sell order stays until tonight's close.")
    return False


def run(account: LondonAccount) -> bool:
    """Buy before the open with both order types and sell after it."""
    now = london_now()
    if now.weekday() >= _SATURDAY or not _FIRST_START <= now.time() <= _LAST_START:
        account.say("not started", text="start this between 07:00 and 07:47 in London on a trading day")
        return False
    tested = funds()
    held = account.positions()
    working = {order.symbol for order in account.open_orders()}
    if {fund.symbol for fund in tested} & (set(held) | working):
        account.say("not started", text="the account already holds or trades these funds", held=held)
        return False
    for fund in tested:
        account.look_up(fund)
    if london_now().time() > _LAST_START:
        account.say("not started", text="it is too late for the auction")
        return False

    orders: list[tuple[Fund, int]] = []
    try:
        for fund in tested:
            orders.append((fund, account.buy(fund)))  # noqa: PERF401 - keeps the first if the second fails
        time.sleep(10)
        for fund, order_id in list(orders):
            if account.filled[order_id] == 0 and account.over(order_id) and fund.tif == "AUC":
                account.say("fallback", text=f"{fund.symbol} gets a day order, because its auction order was refused")
                orders.append((fund, account.buy(fund, orderType="LMT", tif="DAY")))
        until_open = (datetime.combine(now.date(), _OPEN, _LONDON) - london_now()).total_seconds()
        account.say("waiting", minutes=round(until_open / 60, 1), orders=account.status)
        limit = (datetime.combine(now.date(), _GIVE_UP_BUYING, _LONDON) - london_now()).total_seconds()
        wait(lambda: all(account.over(order_id) for _, order_id in orders), limit)
    finally:
        for _, order_id in orders:
            account.cancel(order_id)
        time.sleep(2)  # the price of a fill can come after its status
        sold = [sell(account, fund, order_id) for fund, order_id in orders if account.filled[order_id] > 0]
    wait(
        lambda: False, max(0.0, 5 * 60 - (london_now() - datetime.combine(now.date(), _OPEN, _LONDON)).total_seconds())
    )
    for fund in tested:
        try:
            account.first_bars(fund)
        except TimeoutError as exc:
            account.say("message", text=str(exc))
    left = {symbol: size for symbol, size in account.positions().items() if symbol in {f.symbol for f in tested}}
    account.say("result", bought=len(sold), sold=sum(sold), left=left)
    return all(sold) and not left


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=("check", "run"))
    parser.add_argument("--log", type=Path, required=True, help="file that gets a line for everything TWS says")
    args = parser.parse_args()
    ibkr = yaml.safe_load(_CONFIG.read_text(encoding="utf-8"))["ibkr"]
    with args.log.open("a", encoding="utf-8") as log:
        account = LondonAccount(ibkr["host"], int(ibkr["port"]), log)
        try:
            return 0 if (check if args.step == "check" else run)(account) else 1
        finally:
            account.disconnect()


if __name__ == "__main__":
    sys.exit(main())
