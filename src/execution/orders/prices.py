"""Latest known price of each symbol, for valuing positions.

Held positions are priced by the broker, which sends its own marks about every
three minutes without a market data subscription. Other symbols use the last
daily close. That is enough here: stops and targets sit at the broker, so
nothing waits for these prices to protect a position.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from decimal import Decimal


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_CONSUMER_NAME = "prices"
_EVENT_TYPES: frozenset[str] = frozenset({"portfolio_update", "account_value", "reconnection_complete"})


class PriceBook:
    """Holds the newest price of each symbol. Implements ``SymbolPriceProvider``."""

    def __init__(self, *, gateway: Any, currency_of: Callable[[str], str] = lambda _symbol: "USD") -> None:
        self._gateway = gateway
        self._currency_of = currency_of
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._prices: dict[str, tuple[Decimal, datetime]] = {}
        self._changed = asyncio.Event()
        self.broker_net_liquidation: Decimal | None = None
        """What IBKR says the account is worth, in the account's base currency."""
        self.account_currency: str | None = None
        """The base currency of the account at IBKR."""
        self.cash: dict[str, Decimal] = {}
        """Cash by currency. Negative is a loan from IBKR."""
        self.margin: dict[str, Decimal] = {}
        """Margin figures under the names of IBKR, such as ``ExcessLiquidity``, in the account's base currency."""
        self.account_values_at: datetime | None = None
        """When IBKR last sent a figure of the account."""
        gateway.register_consumer(_CONSUMER_NAME, self._queue, _EVENT_TYPES)

    async def run(self) -> None:
        """Subscribe to the broker's marks and record them until cancelled."""
        await self._subscribe()
        while True:
            event = await self._queue.get()
            if event["type"] == "reconnection_complete":
                await self._subscribe()
            elif event["type"] == "account_value":
                self._take_account_value(event["key"], event["currency"], to_execution_decimal(event["value"]))
                self.account_values_at = event["timestamp"]
            elif event["position"] != 0 and self._is_ours(event["contract"]):
                self.update(event["contract"]["symbol"], event["market_price"], event["timestamp"])

    def _is_ours(self, contract: dict[str, Any]) -> bool:
        """Whether this is the listing that Atlas trades. VUSA, for one, also has prices in euros, in Amsterdam."""
        return bool(contract["currency"] == self._currency_of(contract["symbol"]))

    def _take_account_value(self, key: str, currency: str, value: Decimal) -> None:
        if key == "NetLiquidation":
            self.broker_net_liquidation, self.account_currency = value, currency
            self._changed.set()
            return
        if key != "CashBalance":
            self.margin[key] = value
            return
        known = self.cash.get(currency)
        if value < 0 and (known is None or known >= 0):
            logger.warning(
                "The account owes %s %s: IBKR lends it and charges interest. Atlas does not convert cash itself.",
                -value,
                currency,
                extra=_DOMAIN,
            )
        self.cash[currency] = value

    async def wait_for_account_currency(self, timeout: float) -> str | None:
        """The base currency of the account at IBKR, or ``None`` if it does not arrive in time."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self.account_currency is None:
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), deadline - asyncio.get_running_loop().time())
            except TimeoutError:
                break
        return self.account_currency

    async def _subscribe(self) -> None:
        try:
            await self._gateway.request_account_updates()
        except Exception:
            logger.critical("Could not ask IBKR for position prices", exc_info=True, extra=_DOMAIN)

    def update(self, symbol: str, price: float, when: datetime) -> None:
        """Record a price, unless it is unusable or older than the one held."""
        if not math.isfinite(price) or price <= 0:
            return
        known = self._prices.get(symbol)
        if known is None or when >= known[1]:
            self._prices[symbol] = (to_execution_decimal(price), when)
            self._changed.set()

    def update_close(self, symbol: str, close: float, bar_start: datetime) -> None:
        """Record the close of a daily bar, which is stamped with midnight UTC of its day.

        It replaces every price of that session, and gives way to any later one.
        """
        self.update(symbol, close, bar_start + timedelta(days=1))

    def get_last_price(self, symbol: str) -> Decimal | None:
        """The newest price of *symbol*, or ``None`` if none is known."""
        known = self._prices.get(symbol)
        return known[0] if known is not None else None

    async def wait_for(self, symbols: Callable[[], set[str]], timeout: float) -> set[str]:
        """Wait until every symbol has a price. Returns those still without one."""
        deadline = asyncio.get_running_loop().time() + timeout
        while missing := {s for s in symbols() if s not in self._prices}:
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), deadline - asyncio.get_running_loop().time())
            except TimeoutError:
                return missing
        return set()
