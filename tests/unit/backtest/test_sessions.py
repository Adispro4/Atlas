"""The sessions of the US exchanges."""

from __future__ import annotations

import sys
from datetime import date

import pytest

from src.backtest.sessions import us_sessions
from src.core.errors import StrategyBacktestError


def test_weekends_and_holidays_are_left_out_and_both_ends_count() -> None:
    assert us_sessions(date(2025, 12, 31), date(2026, 1, 5)) == [date(2025, 12, 31), date(2026, 1, 2), date(2026, 1, 5)]
    assert us_sessions(date(2026, 1, 3), date(2026, 1, 4)) == []
    assert us_sessions(date(2026, 1, 6), date(2026, 1, 5)) == []


def test_a_long_history_is_covered() -> None:
    assert us_sessions(date(1995, 1, 3), date(1995, 1, 3)) == [date(1995, 1, 3)]


def test_a_missing_calendar_names_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "exchange_calendars", None)
    with pytest.raises(StrategyBacktestError, match="uv sync --extra dev --extra research"):
        us_sessions(date(2026, 1, 5), date(2026, 1, 9))
