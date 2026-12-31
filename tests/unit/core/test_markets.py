"""Opening times of each market around the clock changes, which New York and London make on different days."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest
import time_machine

from src.core.markets import LONDON, US, Market, first_to_open


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("market", "day", "opening"),
    [
        (US, date(2026, 3, 6), "2026-03-06T14:30"),
        (US, date(2026, 3, 9), "2026-03-09T13:30"),  # New York has moved, London not
        (LONDON, date(2026, 3, 27), "2026-03-27T08:00"),
        (LONDON, date(2026, 3, 30), "2026-03-30T07:00"),
        (LONDON, date(2026, 10, 23), "2026-10-23T07:00"),
        (LONDON, date(2026, 10, 26), "2026-10-26T08:00"),  # London has moved back, New York not
        (US, date(2026, 10, 30), "2026-10-30T13:30"),
        (US, date(2026, 11, 2), "2026-11-02T14:30"),
    ],
)
def test_the_open_and_the_day_it_begins(market: Market, day: date, opening: str) -> None:
    opens = _utc(opening)
    assert market.at(day, market.opens) == opens
    assert market.last_open(opens) == day
    assert market.last_open(opens - timedelta(seconds=1)) == day - timedelta(days=1)


@pytest.mark.parametrize(
    ("now", "london", "new_york"),
    [
        ("2026-06-30T23:30", date(2026, 7, 1), date(2026, 6, 30)),
        ("2026-03-10T03:59", date(2026, 3, 10), date(2026, 3, 9)),
        ("2026-11-02T04:59", date(2026, 11, 2), date(2026, 11, 1)),
    ],
)
def test_today_is_the_date_there(now: str, london: date, new_york: date) -> None:
    with time_machine.travel(_utc(now), tick=False):
        assert (LONDON.today(), US.today()) == (london, new_york)


def test_without_a_market_in_use_the_day_is_that_of_the_us() -> None:
    assert first_to_open([]) is US
    assert first_to_open(["US"]) is US
    assert first_to_open(["LONDON"]) is LONDON


@pytest.mark.parametrize(
    "now", ["2026-03-10T12:00", "2026-07-01T06:00", "2026-10-28T12:00", "2026-11-03T12:00", "2026-12-29T23:00"]
)
def test_london_opens_before_new_york(now: str) -> None:
    with time_machine.travel(_utc(now), tick=False):
        assert first_to_open(["US", "LONDON"]) is LONDON


@pytest.mark.parametrize("now", ["2026-12-30T02:00", "2026-07-01T00:00"])
def test_london_opens_first_also_when_new_york_is_still_on_the_day_before(now: str) -> None:
    """A start in these hours must give the same first market as one during the day."""
    with time_machine.travel(_utc(now), tick=False):
        assert first_to_open(["US", "LONDON"]) is LONDON


def test_each_time_of_day_is_local() -> None:
    assert LONDON.at(date(2026, 7, 1), time(7, 15)) == _utc("2026-07-01T06:15")
    assert LONDON.at(date(2026, 12, 29), time(7, 15)) == _utc("2026-12-29T07:15")


@pytest.mark.parametrize(("own", "other"), [(US, LONDON), (LONDON, US)])
def test_earlier_dates_are_exactly_the_sessions_that_had_closed_when_a_strategy_decides(
    own: Market, other: Market
) -> None:
    """So a strategy may read the bars of another market up to the day before, whenever before the open it runs."""
    for number in range(3 * 365):
        day = date(2026, 1, 1) + timedelta(days=number)
        assert other.at(day - timedelta(days=1), other.bar_final) <= own.at(day, time(0, 0))
        assert other.at(day, other.closes) > own.at(day, own.opens)
