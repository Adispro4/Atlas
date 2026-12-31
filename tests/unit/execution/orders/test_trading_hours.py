"""Regular trading hours read from IBKR's contract details."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from src.core.markets import US
from src.execution.orders.trading_hours import TradingHours


# Christmas week, as TWS reports it: a half day, a holiday, and overnight sessions
HOURS = (
    "20261223:0930-20261223:1600;20261224:0930-20261224:1300;20261225:CLOSED;20261226:CLOSED;"
    "20261227:2000-20261228:0350;20261228:0400-20261228:2000;20261229:0930-20261229:1600"
)


@pytest.fixture
def hours() -> TradingHours:
    trading_hours = TradingHours()
    trading_hours.update("AAPL", HOURS, "US/Eastern")
    return trading_hours


@pytest.mark.parametrize(
    ("utc", "is_open", "opens_later"),
    [
        ("2026-12-23T14:29", False, True),
        ("2026-12-23T14:30", True, False),
        ("2026-12-23T20:59", True, False),
        ("2026-12-23T21:00", False, False),
        ("2026-12-24T17:59", True, False),
        ("2026-12-24T18:00", False, False),  # half day
        ("2026-12-25T14:00", False, False),  # holiday
        ("2026-12-28T02:00", False, False),  # overnight session on Sunday evening
        ("2026-12-28T13:00", False, True),  # 08:00, listed as open, but not regular hours
        ("2026-12-28T21:30", False, False),  # 16:30, likewise
        ("2026-12-29T15:00", True, False),
        ("2026-12-30T15:00", False, False),  # not reported
    ],
)
def test_open_and_opening_later(hours: TradingHours, utc: str, is_open: bool, opens_later: bool) -> None:
    now = datetime.fromisoformat(utc).replace(tzinfo=UTC)
    assert hours.is_within_rth("AAPL", now) is is_open
    assert hours.opens_later_today("AAPL", now) is opens_later


def test_a_holiday_is_known_and_an_unlisted_day_is_not(hours: TradingHours) -> None:
    assert hours.session("MSFT", date(2026, 12, 29)) is None  # neither it nor its market has hours
    hours.update_market(US, "20261225:0930-20261225:1600", "US/Eastern")
    assert hours.session("AAPL", date(2026, 12, 25)) is None  # its own holiday, not the market's session
    assert hours.session("MSFT", date(2026, 12, 25)) is not None
    hours.update_market(US, HOURS, "US/Eastern")
    assert hours.knows_market(US, date(2026, 12, 25))
    assert hours.market_session(US, date(2026, 12, 25)) is None
    assert not hours.knows_market(US, date(2026, 12, 30))


@pytest.mark.parametrize(
    ("text", "zone"),
    [("", "US/Eastern"), ("20261229:open", "US/Eastern"), (HOURS, "Nowhere"), (HOURS, "")],
)
def test_unknown_symbol_and_unreadable_hours_count_as_closed(hours: TradingHours, text: str, zone: str) -> None:
    """Until the market's hours are known. They stand for every symbol without readable hours of its own."""
    now = datetime(2026, 12, 29, 15, 0, tzinfo=UTC)
    assert not hours.is_within_rth("MSFT", now)
    hours.update("MSFT", text, zone)
    assert not hours.is_within_rth("MSFT", now)
    hours.update_market(US, HOURS, "US/Eastern")
    assert hours.is_within_rth("MSFT", now)
    assert not hours.is_within_rth("MSFT", datetime(2026, 12, 25, 15, 0, tzinfo=UTC))


def test_a_symbol_keeps_its_own_hours(hours: TradingHours) -> None:
    hours.update_market(US, "20261229:0930-20261229:1600;20261223:CLOSED", "US/Eastern")
    assert hours.is_within_rth("AAPL", datetime(2026, 12, 23, 15, 0, tzinfo=UTC))
    assert not hours.is_within_rth("MSFT", datetime(2026, 12, 23, 15, 0, tzinfo=UTC))
