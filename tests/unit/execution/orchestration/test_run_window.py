"""The trading process holds back downloads around each morning run."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from src.core.run_window import running_accounts
from src.execution.orchestration import run_window


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.file_lock import FileLock


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _config(strategies: tuple[str, ...] = ("a",)) -> SimpleNamespace:
    return SimpleNamespace(
        ibkr=SimpleNamespace(trading_mode="paper"),
        execution=SimpleNamespace(
            strategies=strategies,
            universe_strategies=(),
            daily_wake_time_et="09:00",
            order_submission_deadline_et="09:25",
        ),
    )


class _Clock(datetime):
    """A clock that stands still until the code under test sleeps."""

    current: datetime

    @classmethod
    def now(cls, tz: object = None) -> datetime:
        return cls.current.astimezone(tz)  # type: ignore[arg-type]


def _sleeps(monkeypatch: pytest.MonkeyPatch, start: datetime, count: int) -> list[tuple[datetime, bool]]:
    """Run for *count* sleeps: until when each lasted, and whether downloads were held back meanwhile."""
    _Clock.current = start
    seen: list[tuple[datetime, bool]] = []

    async def sleep_until(target: datetime, *_: asyncio.Event) -> bool:
        seen.append((target, running_accounts() == ["paper"]))
        _Clock.current = max(_Clock.current, target)
        return len(seen) < count

    monkeypatch.setattr(run_window, "datetime", _Clock)
    monkeypatch.setattr(run_window, "sleep_until", sleep_until)
    asyncio.run(run_window.hold_run_windows(_config()))  # type: ignore[arg-type]
    return seen


def test_holds_from_before_the_wake_time_until_after_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    friday = datetime(2026, 7, 10, 6, 0, tzinfo=UTC)
    monday = timedelta(days=3)
    start, end = datetime(2026, 7, 10, 12, 45, tzinfo=UTC), datetime(2026, 7, 10, 13, 45, tzinfo=UTC)
    assert _sleeps(monkeypatch, friday, 4) == [
        (start, False),
        (end, True),
        (start + monday, False),
        (end + monday, True),
    ]
    assert running_accounts() == []


def test_started_in_the_middle_of_a_window(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 7, 10, 13, 10, tzinfo=UTC)
    assert (_sleeps(monkeypatch, now, 2))[1] == (datetime(2026, 7, 10, 13, 45, tzinfo=UTC), True)


def test_follows_new_york_time_in_winter() -> None:
    start, _ = run_window._window(_config(), date(2026, 12, 30))  # type: ignore[arg-type]
    assert start == datetime(2026, 12, 30, 13, 45, tzinfo=UTC)


def test_does_nothing_without_strategies() -> None:
    asyncio.run(asyncio.wait_for(run_window.hold_run_windows(_config(strategies=())), 1.0))  # type: ignore[arg-type]
    assert running_accounts() == []


def test_a_lock_that_fails_does_not_stop_trading(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _broken(_: FileLock, timeout: float | None = None) -> bool:
        raise PermissionError("no access")

    monkeypatch.setattr("src.core.file_lock.FileLock.acquire", _broken)
    monkeypatch.setattr("tests.unit.execution.orchestration.test_run_window.running_accounts", list)
    assert len(_sleeps(monkeypatch, datetime(2026, 7, 10, 6, 0, tzinfo=UTC), 2)) == 2
    assert "no access" in caplog.text
