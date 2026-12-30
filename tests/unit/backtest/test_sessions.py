"""The sessions of the stock markets."""

from __future__ import annotations

import sys
from datetime import date

import pytest

from src.backtest.sessions import all_days, sessions_of
from src.core.errors import StrategyBacktestError
from src.core.markets import LONDON, US


def test_weekends_and_holidays_are_left_out_and_both_ends_count() -> None:
    assert sessions_of(US, date(2025, 12, 31), date(2026, 1, 5)) == [
        date(2025, 12, 31),
        date(2026, 1, 2),
        date(2026, 1, 5),
    ]
    assert sessions_of(US, date(2026, 1, 3), date(2026, 1, 4)) == []
    assert sessions_of(US, date(2026, 1, 6), date(2026, 1, 5)) == []


def test_a_long_history_is_covered() -> None:
    assert sessions_of(US, date(1995, 1, 3), date(1995, 1, 3)) == [date(1995, 1, 3)]


def test_a_missing_calendar_names_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "exchange_calendars", None)
    with pytest.raises(StrategyBacktestError, match="uv sync --extra dev --extra research"):
        sessions_of(US, date(2026, 1, 5), date(2026, 1, 9))


@pytest.mark.parametrize(
    ("first", "last", "new_york", "london"),
    [
        (date(2026, 5, 22), date(2026, 5, 26), [22, 26], [22, 26]),  # a holiday in both
        (date(2026, 7, 2), date(2026, 7, 3), [2], [2, 3]),
        (date(2026, 8, 28), date(2026, 8, 31), [28, 31], [28]),
        (date(2026, 12, 28), date(2026, 12, 29), [28, 29], [29]),
    ],
)
def test_each_market_has_its_own_holidays(first: date, last: date, new_york: list[int], london: list[int]) -> None:
    assert [day.day for day in sessions_of(US, first, last)] == new_york
    assert [day.day for day in sessions_of(LONDON, first, last)] == london


def test_the_days_of_several_markets_count_once() -> None:
    both = {market.name: sessions_of(market, date(2026, 12, 24), date(2026, 12, 29)) for market in (US, LONDON)}
    assert all_days(both) == [date(2026, 12, 24), date(2026, 12, 28), date(2026, 12, 29)]
