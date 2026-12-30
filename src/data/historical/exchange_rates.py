"""Daily exchange rates from IBKR: downloading, storing and reading them.

IBKR has no trades for currencies, so the rate is the middle between bid and
ask at the end of each day. They are stored like other bars, under
``CASH/GBP.USD/1_day``, without an entry in the download metadata: the
normalizer and ``update`` know stock exchange sessions only.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

import pandas as pd

from src.core.contracts import ForexContract
from src.core.currency import ExchangeRates
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from collections.abc import Iterable
    from decimal import Decimal

    from ibapi.contract import Contract

    from src.data.historical.parquet_store import ParquetStore


__all__: list[str] = ["download_rates", "load_rates"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_SEC_TYPE = "CASH"
_BAR_SIZE = "1 day"
_REQUEST = timedelta(days=365)
_OVERLAP = timedelta(days=7)
"""IBKR leaves out the end day of a request and may start it a day late, so requests must overlap."""

_COLUMNS = ["open", "high", "low", "close", "volume"]


class HistoryClient(Protocol):
    """What this module needs of ``ResearchClient``."""

    def fetch_historical_data(
        self,
        contract: Contract,
        end_datetime: str,
        duration_str: str,
        bar_size: str,
        what_to_show: str = ...,
        use_rth: int = ...,
    ) -> list[dict[str, object]]: ...


def download_rates(client: HistoryClient, store: ParquetStore, pair: tuple[str, str], start: date) -> int:
    """Store the daily rates of *pair* from *start* until yesterday, and return how many days are new.

    Days that are stored already are not requested again. Today is left out,
    because its rate is not final.
    """
    symbol = ".".join(pair)
    today = datetime.now(UTC).date()
    stored = store.read(symbol, _SEC_TYPE, _BAR_SIZE)
    known = {stamp.date() for stamp in stored.index} if stored is not None else set()
    if known and min(known) - start <= timedelta(days=4):  # a weekend or holiday may precede the first rate
        start = max(known) + timedelta(days=1)

    contract = ForexContract(symbol=pair[0], currency=pair[1]).to_ibapi_contract()
    bars: list[dict[str, object]] = []
    end = today
    while end > start:
        days = min(_REQUEST, end - start + _OVERLAP)
        received = client.fetch_historical_data(
            contract=contract,
            end_datetime=f"{end:%Y%m%d} 00:00:00 UTC",
            duration_str="1 Y" if days == _REQUEST else f"{days.days} D",
            bar_size=_BAR_SIZE,
            what_to_show="MIDPOINT",
            use_rth=0,
        )
        if not received:
            break  # IBKR's history starts later than asked for
        bars += received
        end -= days - _OVERLAP

    new = {
        bar["timestamp"]: bar
        for bar in bars
        if isinstance(stamp := bar["timestamp"], datetime) and stamp.date() < today and stamp.date() not in known
    }
    if new:
        frame = pd.DataFrame(list(new.values())).set_index("timestamp").sort_index()
        frame["volume"] = 0.0  # IBKR sends -1
        store.write(frame[_COLUMNS].astype("float64"), symbol, _SEC_TYPE, _BAR_SIZE)
    logger.info("Exchange rates %s: %d new days", symbol, len(new), extra=_DOMAIN)
    return len(new)


def load_rates(store: ParquetStore, pairs: Iterable[tuple[str, str]]) -> ExchangeRates:
    """The stored daily rates of *pairs*. A pair without any is left out."""
    rates: dict[tuple[str, str], dict[date, Decimal]] = {}
    for pair in pairs:
        frame = store.read(".".join(pair), _SEC_TYPE, _BAR_SIZE)
        if frame is not None:
            days = pd.DatetimeIndex(frame.index).date
            rates[pair] = dict(zip(days, map(to_execution_decimal, frame["close"]), strict=True))
    return ExchangeRates(rates)
