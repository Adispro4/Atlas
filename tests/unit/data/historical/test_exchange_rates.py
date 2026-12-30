"""Download and storage of daily exchange rates."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.core.currency import MissingRateError
from src.data.historical.exchange_rates import download_rates, load_rates
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from pathlib import Path

PAIR = ("GBP", "USD")
TODAY = datetime(2026, 12, 30, 15, 0, tzinfo=UTC)


class FakeIbkr:
    """Has a rate for each weekday from *first* on: 1 plus the day of the year in ten-thousandths."""

    def __init__(self, first: date = date(2005, 1, 3)) -> None:
        self.first = first
        self.requests: list[tuple[str, str, str]] = []

    def fetch_historical_data(self, **request: Any) -> list[dict[str, object]]:
        contract = request["contract"]
        assert (contract.symbol, contract.currency, contract.secType, contract.exchange) == (*PAIR, "CASH", "IDEALPRO")
        self.requests.append((request["end_datetime"], request["duration_str"], request["what_to_show"]))
        end = datetime.strptime(request["end_datetime"][:8], "%Y%m%d").replace(tzinfo=UTC)
        count, unit = request["duration_str"].split()
        day = end - timedelta(days=364 if unit == "Y" else int(count) - 1)  # a year starts a day late
        bars: list[dict[str, object]] = []
        while day < end:  # IBKR leaves the day of the end time out
            if day.weekday() < 5 and day.date() >= self.first:
                rate = 1 + day.timetuple().tm_yday / 10_000
                bars.append({"timestamp": day, "open": 1.0, "high": 2.0, "low": 1.0, "close": rate, "volume": -1.0})
            day += timedelta(days=1)
        return bars


@pytest.fixture
def store(tmp_path: Path) -> ParquetStore:
    return ParquetStore(tmp_path)


@time_machine.travel(TODAY, tick=False)
def test_first_download_and_the_next_one(store: ParquetStore) -> None:
    ibkr = FakeIbkr()
    new = download_rates(ibkr, store, PAIR, date(2024, 1, 1))
    assert [request[1] for request in ibkr.requests] == ["1 Y", "1 Y", "1 Y", "27 D"]
    assert {request[2] for request in ibkr.requests} == {"MIDPOINT"}
    stored = {stamp.date() for stamp in store.read("GBP.USD", "CASH", "1 day").index}
    every_day = [date(2024, 1, 1) + timedelta(days=n) for n in range((TODAY.date() - date(2024, 1, 1)).days)]
    assert [day for day in every_day if day.weekday() < 5 and day not in stored] == []
    assert new == len(stored)
    rates = load_rates(store, [PAIR])
    assert rates.rate(*PAIR, date(2026, 12, 29)).value == Decimal("1.0363")
    assert rates.rate(*PAIR, date(2026, 12, 30)).day == date(2026, 12, 29)  # today is not final

    ibkr.requests.clear()
    assert download_rates(ibkr, store, PAIR, date(2024, 1, 1)) == 0
    assert ibkr.requests == []
    with time_machine.travel(TODAY + timedelta(days=2), tick=False):
        assert download_rates(ibkr, store, PAIR, date(2024, 1, 1)) == 2
    assert ibkr.requests == [("20270101 00:00:00 UTC", "9 D", "MIDPOINT")]


@time_machine.travel(TODAY, tick=False)
def test_an_earlier_start_fills_the_front(store: ParquetStore) -> None:
    ibkr = FakeIbkr()
    download_rates(ibkr, store, PAIR, date(2026, 6, 1))
    download_rates(ibkr, store, PAIR, date(2025, 6, 2))
    assert load_rates(store, [PAIR]).rate(*PAIR, date(2025, 6, 3)).day == date(2025, 6, 3)


@time_machine.travel(TODAY, tick=False)
def test_history_that_starts_later_than_asked(store: ParquetStore) -> None:
    ibkr = FakeIbkr(first=date(2026, 3, 2))
    download_rates(ibkr, store, PAIR, date(2010, 1, 1))
    assert len(ibkr.requests) == 2  # stops at the first empty answer
    with pytest.raises(MissingRateError):
        load_rates(store, [PAIR]).rate(*PAIR, date(2026, 3, 1))


def test_a_pair_without_rates_is_left_out(store: ParquetStore) -> None:
    with pytest.raises(MissingRateError):
        load_rates(store, [PAIR]).rate(*PAIR, date(2026, 3, 1))
