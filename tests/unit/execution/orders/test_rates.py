"""LiveRates: the exchange rate while trading."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import time_machine

from src.core.currency import MissingRateError, NewestRate
from src.core.errors import IBKRError
from src.execution.orchestration.broker_requests import BrokerRequests
from src.execution.orders import rates as rates_module
from src.execution.orders.rates import LiveRates


NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
CURRENCIES = {"AAPL": "USD", "VUAG": "GBP"}


def _rate(value: str, age: timedelta = timedelta(0), now: datetime = NOW) -> NewestRate:
    return NewestRate(Decimal(value), now - age)


class Source:
    """Answers with the given values in turn. The last one repeats."""

    def __init__(self, *answers: NewestRate | Exception) -> None:
        self.answers = list(answers)
        self.asked: list[Any] = []

    async def newest_rate(self, contract: Any) -> NewestRate:
        self.asked.append(contract)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class Store:
    def __init__(self, saved: NewestRate | None = None, *, broken: bool = False) -> None:
        self.saved = saved
        self.broken = broken
        self.pairs: list[tuple[str, str]] = []

    def load_rate(self, pair: tuple[str, str]) -> NewestRate | None:
        self.pairs.append(pair)
        return self.saved

    def save_rate(self, pair: tuple[str, str], rate: NewestRate) -> None:
        if self.broken:
            raise sqlite3.OperationalError("database is locked")
        self.pairs.append(pair)
        self.saved = rate


def _rates(source: Source, base: str = "GBP") -> LiveRates:
    return LiveRates(base, CURRENCIES.__getitem__, source)


def _start(rates: LiveRates, store: Store) -> AsyncMock:
    with patch.object(rates_module.asyncio, "sleep", AsyncMock()) as sleep:
        asyncio.run(rates.start(store))
    return sleep


@pytest.fixture(autouse=True)
def clock() -> Any:
    with time_machine.travel(NOW, tick=False) as traveller:
        yield traveller


def test_start_takes_the_answer_of_ibkr_and_saves_it() -> None:
    source, store = Source(_rate("1.25")), Store(_rate("1.50", timedelta(days=1)))
    rates = _rates(source)
    sleep = _start(rates, store)
    assert rates.rate("GBP", "USD") == Decimal("1.25")
    assert store.saved == _rate("1.25")
    assert store.pairs == [("GBP", "USD"), ("GBP", "USD")]
    assert (source.asked[0].symbol, source.asked[0].currency, source.asked[0].secType) == ("GBP", "USD", "CASH")
    assert len(source.asked) == 1
    sleep.assert_not_awaited()


def test_start_tries_three_times_and_then_uses_the_saved_rate() -> None:
    source = Source(TimeoutError())
    rates = _rates(source)
    sleep = _start(rates, Store(_rate("1.50", timedelta(days=1))))
    assert len(source.asked) == 3
    assert sleep.await_count == 2
    assert rates.rate("GBP", "USD") == Decimal("1.50")


def test_start_succeeds_on_the_third_attempt() -> None:
    source = Source(TimeoutError(), IBKRError(162, "transient", "pacing"), _rate("1.25"))
    rates = _rates(source)
    _start(rates, Store())
    assert len(source.asked) == 3
    assert rates.rate("GBP", "USD") == Decimal("1.25")


def test_start_without_any_rate_is_refused() -> None:
    source = Source(IBKRError(162, "transient", "no data"))
    with pytest.raises(MissingRateError):
        _start(_rates(source), Store())
    assert len(source.asked) == 3


def test_failed_refresh_keeps_the_rate_and_warns_while_it_is_recent(
    caplog: pytest.LogCaptureFixture, clock: Any
) -> None:
    source = Source(_rate("1.25"), TimeoutError())
    rates = _rates(source)
    _start(rates, Store())
    clock.move_to(NOW + timedelta(days=4))
    assert asyncio.run(rates.refresh()) is False
    assert rates.rate("GBP", "USD") == Decimal("1.25")
    assert [record.levelno for record in caplog.records] == [logging.WARNING]


def test_failed_refresh_is_critical_once_the_rate_is_older_than_four_days(
    caplog: pytest.LogCaptureFixture, clock: Any
) -> None:
    source = Source(_rate("1.25"), TimeoutError())
    rates = _rates(source)
    _start(rates, Store())
    clock.move_to(NOW + timedelta(days=4, seconds=1))
    assert asyncio.run(rates.refresh()) is False
    assert rates.rate("GBP", "USD") == Decimal("1.25")
    assert [record.levelno for record in caplog.records] == [logging.CRITICAL]


def test_an_older_answer_does_not_replace_a_newer_rate() -> None:
    store = Store(_rate("1.50"))
    rates = _rates(Source(_rate("1.25", timedelta(days=1))))
    _start(rates, store)
    assert rates.rate("GBP", "USD") == Decimal("1.50")
    assert store.saved == _rate("1.50")


def test_no_second_request_within_a_minute_of_an_answer(clock: Any) -> None:
    source = Source(_rate("1.25"), _rate("1.30", now=NOW + timedelta(minutes=1)))
    rates = _rates(source)
    _start(rates, Store())
    clock.move_to(NOW + timedelta(seconds=59))
    assert asyncio.run(rates.refresh()) is True
    assert len(source.asked) == 1
    clock.move_to(NOW + timedelta(minutes=1))
    assert asyncio.run(rates.refresh()) is True
    assert len(source.asked) == 2
    assert rates.rate("GBP", "USD") == Decimal("1.30")


def test_a_failed_request_does_not_hold_back_the_next_one() -> None:
    source = Source(TimeoutError(), _rate("1.25"))
    rates = _rates(source)
    assert asyncio.run(rates.refresh()) is False
    assert asyncio.run(rates.refresh()) is True
    assert len(source.asked) == 2


def test_a_rate_that_cannot_be_saved_still_counts(caplog: pytest.LogCaptureFixture) -> None:
    rates = _rates(Source(_rate("1.25")))
    _start(rates, Store(broken=True))
    assert rates.rate("GBP", "USD") == Decimal("1.25")
    assert any("Could not save" in record.getMessage() for record in caplog.records)


def test_rate_in_both_directions_and_into_the_same_currency() -> None:
    rates = _rates(Source(_rate("1.25")))
    _start(rates, Store())
    assert rates.rate("GBP", "USD") == Decimal("1.25")
    assert rates.rate("USD", "GBP") == Decimal("0.8")
    assert rates.rate("GBP", "GBP") == rates.rate("EUR", "EUR") == Decimal(1)
    assert rates.in_views("USD") == {"GBP": Decimal("0.8"), "USD": Decimal(1)}
    assert rates.in_views("GBP") == {"GBP": Decimal(1), "USD": Decimal("1.25")}


@pytest.mark.parametrize(("currency", "into"), [("EUR", "GBP"), ("GBP", "EUR"), ("EUR", "USD")])
def test_an_unknown_currency_has_no_rate(currency: str, into: str) -> None:
    rates = _rates(Source(_rate("1.25")))
    _start(rates, Store())
    with pytest.raises(MissingRateError):
        rates.rate(currency, into)


def test_without_a_rate_only_the_same_currency_can_be_converted() -> None:
    rates = _rates(Source(_rate("1.25")))
    assert rates.rate("GBP", "GBP") == Decimal(1)
    assert rates.is_current() is False
    with pytest.raises(MissingRateError):
        rates.rate("GBP", "USD")


@pytest.mark.parametrize(("base", "symbol", "expected"), [("GBP", "AAPL", "0.8"), ("USD", "VUAG", "1.25")])
def test_to_base_converts_from_the_currency_of_the_symbol(base: str, symbol: str, expected: str) -> None:
    rates = _rates(Source(_rate("1.25")), base)
    _start(rates, Store())
    assert rates.to_base(symbol) == Decimal(expected)


@pytest.mark.parametrize(("age", "allowed"), [(timedelta(days=4), True), (timedelta(days=4, seconds=1), False)])
def test_other_currency_can_be_opened_for_four_days(age: timedelta, allowed: bool) -> None:
    rates = _rates(Source(TimeoutError()))
    _start(rates, Store(_rate("1.25", age)))
    assert rates.can_open("AAPL") is allowed
    assert rates.can_open("VUAG") is True
    assert rates.to_base("AAPL") == Decimal("0.8")


@pytest.mark.parametrize("stops", [1, 2])
def test_run_refreshes_until_a_stop_event_is_set(stops: int) -> None:
    source = Source(_rate("1.25"))
    rates = _rates(source)

    async def run() -> None:
        events = [asyncio.Event() for _ in range(stops)]
        task = asyncio.create_task(rates.run(*events))
        while len(source.asked) < 2:
            await asyncio.sleep(0.005)
        events[-1].set()
        await asyncio.wait_for(task, 5)

    with (
        patch.object(rates_module, "_REFRESH_SECONDS", 0.01),
        patch.object(rates_module, "_JUST_ASKED", timedelta(0)),
    ):
        asyncio.run(run())


def test_run_with_a_set_stop_event_asks_nothing() -> None:
    source = Source(_rate("1.25"))

    async def run() -> None:
        stop = asyncio.Event()
        stop.set()
        await asyncio.wait_for(_rates(source).run(stop), 5)

    asyncio.run(run())
    assert source.asked == []


@pytest.mark.parametrize("close", [0.0, -1.0, float("nan")])
def test_a_rate_that_cannot_be_right_is_no_answer(close: float) -> None:
    requests = BrokerRequests(MagicMock(), MagicMock())
    requests._ask_history = AsyncMock(return_value=[{"bar": {"date": "1798653600", "close": close}}])  # type: ignore[method-assign]
    with pytest.raises(IBKRError):
        asyncio.run(requests.newest_rate(object()))
