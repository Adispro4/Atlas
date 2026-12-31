"""Stores the daily bars of a morning run, so that a day can be replayed as it was traded.

``research.py replay`` and the comparison on the dashboard read the stored
prices. Without this they would end with the last download. It works after the
strategies have run, and nothing that fails here reaches trading.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from src.core.bar_checks import scale_change, with_older_bars
from src.core.contracts import ForexContract
from src.execution.orders.rates import POUND_IN_DOLLARS


if TYPE_CHECKING:
    from collections.abc import Mapping
    from decimal import Decimal

    import pandas as pd


__all__: list[str] = ["BarKeeper"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
_DAILY = "1 day"


class _Store(Protocol):
    """Where the bars are. ``ParquetStore`` implements it."""

    def locked(self, symbol: str, sec_type: str, bar_size: str) -> Any: ...

    def read(self, symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None: ...

    def write(self, df: pd.DataFrame, symbol: str, sec_type: str, bar_size: str) -> Any: ...


class _DailyRates(Protocol):
    """Asks for the exchange rates of past days. ``BrokerRequests`` implements it."""

    async def daily_rates(self, contract: Any, since: date) -> dict[date, Decimal]: ...


class BarKeeper:
    """Adds new days to histories that are stored already. It begins none and leaves no hole in one."""

    def __init__(self, store: _Store, rates: _DailyRates) -> None:
        self._store = store
        self._rates = rates

    async def keep(self, bars: Mapping[str, pd.DataFrame], day: date) -> None:
        """Store the completed *bars* by symbol that the morning of *day* used, and the exchange rates until then.

        Never raises: a failure is logged, and the next morning brings the same days again.
        """
        for symbol, of_symbol in bars.items():
            try:
                await asyncio.to_thread(self._extend, symbol, of_symbol)
            except Exception:
                logger.exception("Could not store the daily bars of %s", symbol, extra=_DOMAIN)
        try:
            await self._keep_rates(day)
        except Exception as exc:
            logger.warning("Could not store the exchange rates: %s", exc or "no answer", extra=_DOMAIN)

    def _extend(self, symbol: str, received: pd.DataFrame) -> None:
        """Add the days after the newest stored one. Stored days stay, unless IBKR adjusted all prices for a split."""
        with self._store.locked(symbol, "STK", _DAILY):
            stored = self._store.read(symbol, "STK", _DAILY)
            if stored is None or stored.empty:
                return
            newest = stored.index[-1]
            if received.index[0] > newest:
                logger.warning(
                    "The stored prices of %s end on %s, too long ago to add new days. Update them on the Data page.",
                    symbol,
                    newest.date(),
                    extra=_DOMAIN,
                )
                return
            factor = scale_change(stored, received)
            if factor is not None:
                logger.warning(
                    "IBKR's prices of %s are now %.4g times the stored ones, which points to a split. "
                    "The stored prices are adjusted.",
                    symbol,
                    factor,
                    extra=_DOMAIN,
                )
                self._store.write(with_older_bars(stored, received, factor), symbol, "STK", _DAILY)
                return
            new = received[received.index > newest]
            if not new.empty:
                self._store.write(new, symbol, "STK", _DAILY)

    async def _keep_rates(self, day: date) -> None:
        import pandas as pd

        base, quote = POUND_IN_DOLLARS
        pair = f"{base}.{quote}"
        stored = await asyncio.to_thread(self._store.read, pair, "CASH", _DAILY)
        if stored is None or stored.empty:
            return
        newest = stored.index[-1].date()
        if newest >= day - timedelta(days=1):
            return
        rates = await self._rates.daily_rates(ForexContract(symbol=base, currency=quote).to_ibapi_contract(), newest)
        new = {when: float(rate) for when, rate in sorted(rates.items()) if newest < when < day}
        if not new:
            return
        index = pd.DatetimeIndex([datetime(when.year, when.month, when.day, tzinfo=UTC) for when in new])
        frame = pd.DataFrame({name: list(new.values()) for name in ("open", "high", "low", "close")}, index=index)
        # The columns and the volume are those of ``download_rates()``.
        await asyncio.to_thread(self._store.write, frame.assign(volume=0.0), pair, "CASH", _DAILY)
