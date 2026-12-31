"""The prices that a morning run used are stored, without a hole and without touching trading."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from src.data.historical.parquet_store import ParquetStore
from src.execution.orchestration.bar_keeper import BarKeeper


if TYPE_CHECKING:
    from pathlib import Path

TODAY = date(2026, 12, 31)


def _bars(days: list[str], closes: list[float], volume: float = 1000.0) -> pd.DataFrame:
    index = pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days], name="timestamp")
    frame = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close"), closes), index=index)
    return frame.assign(volume=volume)


class _Rates:
    def __init__(self, rates: dict[date, Decimal] | Exception) -> None:
        self.rates = rates
        self.asked: list[date] = []

    async def daily_rates(self, _contract: Any, since: date) -> dict[date, Decimal]:
        self.asked.append(since)
        if isinstance(self.rates, Exception):
            raise self.rates
        return self.rates


@pytest.fixture
def store(tmp_path: Path) -> ParquetStore:
    return ParquetStore(tmp_path)


def _keep(store: Any, bars: dict[str, pd.DataFrame], rates: _Rates | None = None) -> None:
    asyncio.run(BarKeeper(store, rates or _Rates({})).keep(bars, TODAY))


def _closes(store: ParquetStore, symbol: str = "AAPL", sec_type: str = "STK") -> dict[str, float]:
    frame = store.read(symbol, sec_type, "1 day")
    assert frame is not None
    return {f"{stamp:%m-%d}": round(float(close), 6) for stamp, close in frame["close"].items()}


def test_new_days_are_added_and_stored_ones_stay(store: ParquetStore) -> None:
    store.write(
        _bars(["2026-12-23", "2026-12-24", "2026-12-28"], [10, 11, 12]).astype("float64"), "AAPL", "STK", "1 day"
    )

    received = _bars(["2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30"], [11.0, 12.05, 13.0, 14.0])
    _keep(store, {"AAPL": received.assign(synthetic=False)})

    assert _closes(store) == {"12-23": 10, "12-24": 11, "12-28": 12, "12-29": 13, "12-30": 14}


def test_no_history_is_begun_and_no_hole_is_left(store: ParquetStore) -> None:
    store.write(_bars(["2026-12-01"], [10.0]), "AAPL", "STK", "1 day")
    received = _bars(["2026-12-29", "2026-12-30"], [13.0, 14.0]).assign(synthetic=False)

    _keep(store, {"AAPL": received, "MSFT": received})

    assert _closes(store) == {"12-01": 10}
    assert store.read("MSFT", "STK", "1 day") is None


def test_a_split_adjusts_the_stored_prices(store: ParquetStore) -> None:
    days = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-28"]
    store.write(_bars(days, [100.0, 102.0, 104.0, 106.0, 108.0]), "AAPL", "STK", "1 day")

    received = _bars([*days[1:], "2026-12-29"], [51.0, 52.0, 53.0, 54.0, 55.0], volume=2000.0)
    _keep(store, {"AAPL": received.assign(synthetic=False)})

    assert _closes(store) == {"12-21": 50, "12-22": 51, "12-23": 52, "12-24": 53, "12-28": 54, "12-29": 55}
    assert store.read("AAPL", "STK", "1 day")["volume"].tolist() == [2000.0] * 6


def test_the_rates_reach_until_yesterday(store: ParquetStore) -> None:
    store.write(_bars(["2026-12-28"], [1.25], volume=0.0), "GBP.USD", "CASH", "1 day")
    rates = _Rates({date(2026, 12, day): Decimal(f"1.{day}") for day in (28, 29, 30, 31)})

    _keep(store, {}, rates)
    _keep(store, {}, rates)

    assert _closes(store, "GBP.USD", "CASH") == {"12-28": 1.25, "12-29": 1.29, "12-30": 1.3}
    assert rates.asked == [date(2026, 12, 28)], "the second time there is nothing left to ask for"


def test_a_failure_reaches_nobody(store: ParquetStore, monkeypatch: pytest.MonkeyPatch) -> None:
    for symbol, sec_type in (("AAPL", "STK"), ("MSFT", "STK"), ("GBP.USD", "CASH")):
        store.write(_bars(["2026-12-29"], [10.0]), symbol, sec_type, "1 day")
    write = store.write

    def broken(df: pd.DataFrame, symbol: str, *where: str) -> Any:
        if symbol == "AAPL":
            raise OSError("disk full")
        return write(df, symbol, *where)

    monkeypatch.setattr(store, "write", broken)
    received = _bars(["2026-12-29", "2026-12-30"], [10.0, 11.0]).assign(synthetic=False)

    _keep(store, {"AAPL": received, "MSFT": received}, _Rates(TimeoutError()))

    assert _closes(store) == {"12-29": 10}
    assert _closes(store, "MSFT") == {"12-29": 10, "12-30": 11}
