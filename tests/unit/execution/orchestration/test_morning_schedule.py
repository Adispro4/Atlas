"""Tests for MorningSchedule: which mornings strategies run on, and until when."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import time_machine
from hypothesis import given
from hypothesis import strategies as st

from src.core.alerts import alert_of
from src.core.config import ExecutionConfig
from src.core.errors import IBKRError
from src.core.markets import US
from src.execution.orchestration import schedule as schedule_module
from src.execution.orchestration.schedule import MorningSchedule
from src.execution.orders.trading_hours import TradingHours


class _Calendar:
    """Answers like IBKR for a market that is closed on *holidays*."""

    def __init__(self, *holidays: date) -> None:
        self.holidays = holidays
        self.failures = 0
        self.asked_since: list[date] = []

    def _opens(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    async def contract_details(self, _contract: Any) -> list[dict[str, Any]]:
        if self.failures:
            self.failures -= 1
            raise TimeoutError
        today = datetime.now(US.zone).date()
        days = [today + timedelta(days=ahead) for ahead in range(6)]
        parts = [f"{d:%Y%m%d}:0930-{d:%Y%m%d}:1600" if self._opens(d) else f"{d:%Y%m%d}:CLOSED" for d in days]
        return [{"liquidHours": ";".join(parts), "timeZoneId": "US/Eastern"}]

    async def past_sessions(self, _contract: Any, since: date) -> set[date]:
        self.asked_since.append(since)
        if since < date(2025, 1, 1):
            raise TimeoutError
        today = datetime.now(US.zone).date()
        days = (since + timedelta(days=n) for n in range((today - since).days + 1))
        return {day for day in days if self._opens(day)}


def _schedule(*holidays: date, **config: Any) -> MorningSchedule:
    return MorningSchedule(_Calendar(*holidays), TradingHours(), ExecutionConfig(**config))  # type: ignore[arg-type]


def _next_run(schedule: MorningSchedule, after: date | None = None, *, ran: bool = False) -> date | None:
    async def _run() -> date | None:
        return await asyncio.wait_for(schedule.next_run(after, lambda _day: ran, asyncio.Event()), 5)

    return asyncio.run(_run())


@pytest.mark.parametrize(
    ("day", "frequency", "expected"),
    [
        ("2026-12-29", "daily", True),
        ("2026-12-28", "weekly", True),  # Monday
        ("2026-12-29", "weekly", False),
        ("2026-09-08", "weekly", True),  # Tuesday after Labor Day
        ("2026-09-09", "weekly", False),
        ("2027-01-04", "monthly", True),  # January starts with a holiday and a weekend
        ("2027-01-05", "monthly", False),
    ],
)
def test_is_due(day: str, frequency: str, expected: bool) -> None:
    schedule = _schedule(date(2026, 9, 7), date(2027, 1, 1))
    with time_machine.travel(f"{day}T14:00:00Z", tick=False):
        asyncio.run(schedule.refresh())
    assert schedule.is_due(frequency, date.fromisoformat(day)) is expected


@given(st.dates(date(2026, 1, 1), date(2030, 12, 31)), st.integers(min_value=0, max_value=4))
def test_weekly_runs_once_a_week_and_never_on_a_weekend(monday: date, weekly_day: int) -> None:
    monday -= timedelta(days=monday.weekday())
    schedule = _schedule(weekly_rebalance_day=weekly_day)
    due = []
    for day in (monday + timedelta(days=n) for n in range(7)):
        with time_machine.travel(datetime(day.year, day.month, day.day, 14, tzinfo=UTC), tick=False):
            asyncio.run(schedule.refresh())
        assert schedule.is_trading_day(day) is (day.weekday() < 5)
        if schedule.is_trading_day(day) and schedule.is_due("weekly", day):
            due.append(day)
    assert due == [monday + timedelta(days=weekly_day)]


def test_last_session_skips_the_weekend_and_a_holiday() -> None:
    schedule = _schedule(date(2026, 12, 25))
    with time_machine.travel("2026-12-28T14:00:00Z", tick=False):
        asyncio.run(schedule.refresh())
    assert schedule.last_session == date(2026, 12, 24)


@pytest.mark.parametrize(
    ("day", "frequency", "first", "count"),
    [
        ("2026-12-28", "daily", date(2026, 12, 24), 1),
        ("2026-12-28", "weekly", date(2026, 12, 21), 4),
        ("2026-12-01", "monthly", date(2026, 11, 2), 21),
    ],
)
def test_new_sessions_are_those_since_the_last_run(day: str, frequency: str, first: date, count: int) -> None:
    schedule = _schedule(date(2026, 12, 25))
    with time_machine.travel(f"{day}T14:00:00Z", tick=False):
        asyncio.run(schedule.refresh())
    sessions = schedule.new_sessions(frequency, date.fromisoformat(day))
    assert (sessions[0], len(sessions)) == (first, count)


@pytest.mark.parametrize(("day", "hour"), [(date(2026, 12, 29), 14), (date(2026, 7, 1), 13)])
def test_deadline_follows_new_york_clock_changes(day: date, hour: int) -> None:
    assert _schedule().deadline(day) == datetime(day.year, day.month, day.day, hour, 20, tzinfo=UTC)


@pytest.mark.parametrize("now", ["2026-12-29T14:00:00Z", "2026-12-29T14:19:59Z"])
def test_start_before_the_deadline_runs_at_once(now: str) -> None:
    with time_machine.travel(now, tick=False):
        assert _next_run(_schedule()) == date(2026, 12, 29)


@pytest.mark.parametrize(("ran", "reports"), [(False, True), (True, False)])
def test_start_after_the_deadline_reports_a_missed_run_once(
    caplog: pytest.LogCaptureFixture, ran: bool, reports: bool
) -> None:
    async def _run() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(_schedule().next_run(None, lambda _day: ran, stop))
        await asyncio.sleep(0.05)
        assert not task.done()
        stop.set()
        assert await task is None

    with time_machine.travel("2026-12-29T14:20:00Z", tick=False):
        asyncio.run(_run())
    assert ("was missed" in caplog.text) is reports


def test_calendar_is_asked_again_until_it_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule_module, "RETRY_SECONDS", 0.01)
    schedule = _schedule()
    schedule._requests.failures = 3  # type: ignore[attr-defined]
    with time_machine.travel("2026-12-29T14:00:00Z", tick=False):
        assert _next_run(schedule) == date(2026, 12, 29)


def test_refresh_fails_without_hours_for_today() -> None:
    schedule = _schedule()

    async def nothing(_contract: Any) -> list[dict[str, Any]]:
        return []

    schedule._requests.contract_details = nothing  # type: ignore[method-assign]
    with time_machine.travel("2026-12-29T14:00:00Z", tick=False), pytest.raises(IBKRError, match="no trading hours"):
        asyncio.run(schedule.refresh())


def test_sessions_of_an_old_position_are_asked_for_once() -> None:
    calendar = _Calendar(date(2026, 12, 25))
    schedule = MorningSchedule(calendar, TradingHours(), ExecutionConfig())  # type: ignore[arg-type]

    async def held(entry: date) -> int:
        return await schedule.sessions_held(entry)

    with time_machine.travel("2026-12-28T14:00:00Z", tick=False):
        assert asyncio.run(held(date(2026, 12, 24))) == 1
        assert asyncio.run(held(date(2026, 12, 28))) == 0
        assert len(calendar.asked_since) == 1
        assert asyncio.run(held(date(2026, 6, 1))) == 149  # 30 weeks less a holiday
        assert asyncio.run(held(date(2026, 7, 1))) == 127
        assert calendar.asked_since[1:] == [date(2026, 6, 1)]
    with time_machine.travel("2026-12-29T14:00:00Z", tick=False):
        assert asyncio.run(held(date(2026, 6, 1))) == 150
        assert schedule.last_session == date(2026, 12, 28)
    assert len(calendar.asked_since) == 3  # the usual 40 days of the new morning


def test_an_unknown_age_does_not_disturb_the_calendar() -> None:
    schedule = _schedule()
    with time_machine.travel("2026-12-29T14:00:00Z", tick=False):
        with pytest.raises(TimeoutError):
            asyncio.run(schedule.sessions_held(date(2024, 6, 3)))
        asyncio.run(schedule.refresh())
        assert schedule.last_session == date(2026, 12, 28)
        assert asyncio.run(schedule.sessions_held(date(2026, 12, 28))) == 1


def _new_york(day: int, hour: int, minute: int = 0, *, month: int = 12, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=US.zone)


@pytest.mark.parametrize(
    ("now", "run"),
    [
        (_new_york(29, 8, 59), _new_york(29, 9)),
        (_new_york(29, 9), _new_york(30, 9)),  # the run of this moment is not upcoming any more
        (_new_york(29, 15), _new_york(30, 9)),
        (_new_york(30, 2).astimezone(UTC), _new_york(30, 9)),
        (_new_york(29, 21).astimezone(UTC), _new_york(30, 9)),  # already the 30th in UTC
        (_new_york(25, 12), _new_york(28, 9)),  # Friday afternoon
        (_new_york(26, 8), _new_york(28, 9)),  # Saturday
    ],
)
def test_the_upcoming_run(now: datetime, run: datetime) -> None:
    schedule = _schedule(markets={"US": {"run": "09:00", "deadline": "09:25"}})
    assert schedule.upcoming_run(now) == run


def test_the_upcoming_run_skips_a_holiday_once_ibkr_has_said_so() -> None:
    schedule = _schedule(date(2027, 1, 1), markets={"US": {"run": "09:00", "deadline": "09:25"}})
    now = _new_york(31, 12)
    holiday = _new_york(1, 9, month=1, year=2027)
    with time_machine.travel(now, tick=False):
        assert schedule.upcoming_run(now) == holiday, "nothing is known yet"
        asyncio.run(schedule.refresh())
        assert schedule.upcoming_run(now) == _new_york(4, 9, month=1, year=2027)


def _alerted(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [found[0] for record in caplog.records if (found := alert_of(record)) is not None]


@pytest.mark.parametrize(
    ("now", "told"),
    [
        ("2026-12-29T14:20:00Z", ["strategy_skipped"]),  # the market is open, so the run could have been made
        ("2026-12-29T22:00:00Z", []),  # the session is over
    ],
)
def test_a_missed_run_is_reported_while_the_market_is_open(
    caplog: pytest.LogCaptureFixture, now: str, told: list[str]
) -> None:
    schedule = _schedule()
    with time_machine.travel(now, tick=False):
        asyncio.run(schedule.refresh())
        schedule._report_missed(date(2026, 12, 29))

    assert _alerted(caplog) == told


def test_no_calendar_until_the_deadline_is_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(schedule_module, "RETRY_SECONDS", 0.01)
    schedule = _schedule()
    schedule._requests.failures = 10**6  # type: ignore[attr-defined]
    schedule.can_retry = lambda: False  # type: ignore[method-assign]

    with time_machine.travel("2026-12-29T14:00:00Z", tick=False):
        assert asyncio.run(schedule._refreshed(asyncio.Event())) is False

    assert _alerted(caplog) == ["strategy_skipped"]


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 9, 11), date(2026, 9, 8)),  # Monday was a holiday, so Tuesday was the run
        (date(2026, 9, 8), date(2026, 8, 31)),  # the run day itself looks a week back
        (date(2026, 9, 1), date(2026, 8, 31)),  # the day after the run
    ],
)
def test_the_last_weekly_run(day: date, expected: date) -> None:
    schedule = _schedule(date(2026, 9, 7))
    with time_machine.travel("2026-09-14T14:00:00Z", tick=False):
        asyncio.run(schedule.refresh())
        assert schedule.last_weekly_run(day) == expected


def test_a_calendar_that_does_not_reach_back_gives_no_weekly_run() -> None:
    schedule = _schedule()
    assert schedule.last_weekly_run(date(2026, 12, 29)) is None  # nothing read yet
    with time_machine.travel("2026-12-29T14:00:00Z", tick=False):
        asyncio.run(schedule.refresh())
        assert schedule.last_weekly_run(date(2026, 11, 1)) is None  # before the first known session


def test_the_sessions_since_a_day() -> None:
    schedule = _schedule(date(2026, 12, 25))
    with time_machine.travel("2026-12-29T14:00:00Z", tick=False):
        asyncio.run(schedule.refresh())
        assert schedule.sessions_since(date(2026, 12, 23)) == [
            date(2026, 12, 23),
            date(2026, 12, 24),
            date(2026, 12, 28),
        ]
        assert schedule.sessions_since(date(2026, 12, 25)) == [date(2026, 12, 28)]
        assert schedule.sessions_since(date(2026, 12, 29)) == []  # today is not completed
