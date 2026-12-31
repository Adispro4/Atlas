"""Exchange rates while trading: the newest one, kept through restarts."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from src.core.contracts import ForexContract
from src.core.currency import VIEW_CURRENCIES, MissingRateError, NewestRate
from src.core.errors import IBKRError
from src.core.waiting import sleep_or_stop


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

POUND_IN_DOLLARS = ("GBP", "USD")
"""The one pair that Atlas needs, as IBKR names it."""

MAX_AGE = timedelta(days=4)
"""Longer than a weekend with a holiday. With an older rate nothing is bought in the other currency."""

_REFRESH_SECONDS = 3600.0
_JUST_ASKED = timedelta(minutes=1)
_START_ATTEMPTS = 3
_START_RETRY_SECONDS = 5.0
_ONE = Decimal(1)


class RateSource(Protocol):
    """Asks for the newest rate. ``BrokerRequests`` implements it."""

    async def newest_rate(self, contract: Any) -> NewestRate: ...


class RateStore(Protocol):
    """Keeps the newest rate. ``StatePersistence`` implements it."""

    def load_rate(self, pair: tuple[str, str]) -> NewestRate | None: ...

    def save_rate(self, pair: tuple[str, str], rate: NewestRate) -> None: ...


class LiveRates:
    """What one unit of each currency is worth in every view currency.

    After ``start()`` there is always a rate, so a position can always be
    valued. Whether it is recent enough to buy with is another question, which
    ``is_current()`` answers.
    """

    def __init__(self, base: str, currency_of: Callable[[str], str], source: RateSource) -> None:
        self.base = base
        """The base currency of the account."""
        self.currency_of = currency_of
        """The currency that a symbol trades in."""
        self._source = source
        self._store: RateStore | None = None
        self._newest: NewestRate | None = None
        self._refreshing = asyncio.Lock()
        self._answered_at: datetime | None = None

    async def start(self, store: RateStore) -> None:
        """Load the last known rate and ask for a newer one.

        Raises ``MissingRateError`` if there is none at all, which can only
        happen before Atlas has ever traded.
        """
        self._store = store
        self._newest = store.load_rate(POUND_IN_DOLLARS)
        for attempt in range(_START_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_START_RETRY_SECONDS)
            if await self.refresh():
                return
        if self._newest is None:
            msg = "IBKR sent no exchange rate between GBP and USD, and none is known from before"
            raise MissingRateError(msg)

    async def refresh(self) -> bool:
        """Ask IBKR for the newest rate. ``False`` if it did not come: the last one then goes on counting."""
        base, quote = POUND_IN_DOLLARS
        async with self._refreshing:
            now = datetime.now(UTC)
            if self._answered_at is not None and now - self._answered_at < _JUST_ASKED:
                return True
            try:
                rate = await self._source.newest_rate(ForexContract(symbol=base, currency=quote).to_ibapi_contract())
            except (IBKRError, TimeoutError) as exc:
                known = self._newest
                logger.log(
                    logging.WARNING if self.is_current() else logging.CRITICAL,
                    "No exchange rate from IBKR: %s. The last one counts: %s",
                    exc or "no answer",
                    f"{known.value} of {known.as_of:%Y-%m-%d %H:%M} UTC" if known is not None else "none",
                    extra=_DOMAIN,
                )
                return False
            self._answered_at = now
            if self._newest is None or rate.as_of >= self._newest.as_of:
                self._newest = rate
                if self._store is not None:
                    try:
                        self._store.save_rate(POUND_IN_DOLLARS, rate)
                    except sqlite3.Error:
                        logger.warning("Could not save the exchange rate", exc_info=True, extra=_DOMAIN)
            return True

    async def run(self, *stop: asyncio.Event) -> None:
        """Refresh the rate every hour until a *stop* event is set."""
        while await sleep_or_stop(_REFRESH_SECONDS, *stop):
            await self.refresh()

    def is_current(self) -> bool:
        """Whether the rate is recent enough to open positions with."""
        return self._newest is not None and datetime.now(UTC) - self._newest.as_of <= MAX_AGE

    def rate(self, currency: str, into: str) -> Decimal:
        """What one unit of *currency* is worth in *into*."""
        if currency == into:
            return _ONE
        if {currency, into} != set(POUND_IN_DOLLARS) or self._newest is None:
            msg = f"No exchange rate from {currency} to {into}"
            raise MissingRateError(msg)
        return self._newest.value if currency == POUND_IN_DOLLARS[0] else _ONE / self._newest.value

    def in_views(self, currency: str) -> Mapping[str, Decimal]:
        """What one unit of *currency* is worth in each view currency."""
        return {view: self.rate(currency, view) for view in VIEW_CURRENCIES}

    def to_base(self, symbol: str) -> Decimal:
        """What one unit of the currency that *symbol* trades in is worth in the account's base currency."""
        return self.rate(self.currency_of(symbol), self.base)

    def can_open(self, symbol: str) -> bool:
        """Whether the rate is recent enough to open a position in *symbol*."""
        return self.currency_of(symbol) == self.base or self.is_current()
