"""What the dashboard reports about a trading process that cannot report itself."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from src.dashboard import app as app_module
from src.dashboard import watcher as watcher_module
from src.dashboard.own_db import OwnDatabase
from src.dashboard.trading_process import ProcessState, ProcessView
from src.dashboard.watcher import Watcher
from tests.unit.dashboard.trading_helpers import live_state


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI


class _Account:
    def __init__(self, mode: str) -> None:
        self.mode, self.label = mode, mode.upper()


class _Process:
    """Answers each look with ``view``, or raises it."""

    def __init__(self, mode: str = "paper") -> None:
        self.account = _Account(mode)
        self.view: ProcessView | Exception = ProcessView(ProcessState.STOPPED, running=False)
        self.looks = 0

    def look(self) -> ProcessView:
        self.looks += 1
        if isinstance(self.view, Exception):
            raise self.view
        return self.view


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.closed = False

    def notify(self, severity: str, event_type: str, message: str, strategy_name: str | None = None) -> None:
        self.sent.append((severity, event_type, message))

    def close(self) -> None:
        self.closed = True


class _Setup:
    def __init__(self, folder: Path, *modes: str) -> None:
        self.now = 0.0
        self.database = OwnDatabase(folder / "dashboard.sqlite")
        self.processes = {mode: _Process(mode) for mode in modes or ("paper",)}
        self.notifier = _Notifier()
        self.watcher = self.new_watcher()

    def new_watcher(self) -> Watcher:
        """As after a restart of the dashboard."""
        return Watcher(
            self.processes,  # type: ignore[arg-type]
            self.notifier,  # type: ignore[arg-type]
            self.database,
            time_zone=ZoneInfo("Europe/London"),
            clock=lambda: self.now,
        )

    def look(self, view: ProcessView | None = None, *, after: float = 30.0, times: int = 1) -> int:
        """Look *times*, *after* seconds apart, and return how many messages were sent in all."""
        if view is not None:
            self.processes["paper"].view = view
        for _ in range(times):
            self.now += after
            self.watcher.look()
        return len(self.notifier.sent)


@pytest.fixture
def setup(tmp_path: Path) -> _Setup:
    return _Setup(tmp_path)


SILENT = ProcessView(ProcessState.SILENT, running=True)
RUNNING = ProcessView(ProcessState.RUNNING, running=True, live=live_state())
STOPPED = ProcessView(ProcessState.STOPPED, running=False)


def _gone(age: timedelta = timedelta(minutes=1)) -> ProcessView:
    return ProcessView(ProcessState.STOPPED, running=False, vanished=True, last_record=datetime.now(UTC) - age)


def test_silent_for_two_minutes_is_told_once(setup: _Setup) -> None:
    assert setup.look(SILENT, times=4) == 0  # 90 seconds since the first
    assert setup.look() == 1

    severity, event, message = setup.notifier.sent[0]
    assert (severity, event) == ("CRITICAL", "process_lost")
    assert message.startswith("PAPER trading runs but does not respond. Stops and targets stay at IBKR.")
    assert "kill switch" in message and "Task Manager" in message
    assert setup.look(times=20) == 1


def test_silence_that_is_broken_starts_again(setup: _Setup) -> None:
    setup.look(SILENT, times=4)
    setup.look(RUNNING)

    assert setup.look(SILENT, times=4) == 0
    assert setup.look() == 1


def test_a_new_silence_after_an_answer_is_told_again(setup: _Setup) -> None:
    setup.look(SILENT, times=5)
    setup.look(RUNNING)

    assert setup.look(SILENT, times=5) == 2


def test_an_unanswered_moment_of_another_kind_does_not_repeat_it(setup: _Setup) -> None:
    setup.look(SILENT, times=5)
    setup.look(ProcessView(ProcessState.CLOSING, running=True))

    assert setup.look(SILENT, times=10) == 1


def test_gone_is_told_at_the_second_look(setup: _Setup) -> None:
    setup.look(RUNNING)
    view = _gone()

    assert setup.look(view) == 0
    assert setup.look() == 1

    message = setup.notifier.sent[0][2]
    assert message.startswith("PAPER trading is gone without saying why.")
    assert f"{view.last_record.astimezone(ZoneInfo('Europe/London')):%H:%M}" in message  # type: ignore[union-attr]
    assert setup.look(times=10) == 1


def test_a_process_that_writes_its_last_line_late_is_not_reported(setup: _Setup) -> None:
    setup.look(RUNNING)
    setup.look(_gone())

    assert setup.look(STOPPED, times=3) == 0


def test_two_different_runs_are_not_two_looks(setup: _Setup) -> None:
    setup.look(_gone(timedelta(minutes=5)))

    assert setup.look(_gone(timedelta(minutes=1))) == 0


def test_a_restart_of_the_dashboard_does_not_repeat_it(setup: _Setup) -> None:
    view = _gone()
    setup.look(view, times=2)
    setup.watcher = setup.new_watcher()

    assert setup.look(times=5) == 1
    assert setup.database.get_setting("reported_gone_paper") == view.last_record.isoformat()  # type: ignore[union-attr]
    assert setup.look(_gone(timedelta(seconds=1)), times=2) == 2  # a later run


@pytest.mark.parametrize(("age", "sent"), [(timedelta(hours=23), 1), (timedelta(hours=25), 0)])
def test_a_run_that_ended_while_nobody_watched(setup: _Setup, age: timedelta, sent: int) -> None:
    assert setup.look(_gone(age), times=3) == sent


def test_a_run_that_was_watched_is_reported_however_old_its_last_line_is(setup: _Setup) -> None:
    setup.look(RUNNING)

    assert setup.look(_gone(timedelta(days=3)), times=2) == 1


@pytest.mark.parametrize(
    "view",
    [
        STOPPED,
        ProcessView(ProcessState.STOPPED, running=False, problem="TWS does not answer"),
        ProcessView(ProcessState.HALTED, running=False),
        ProcessView(ProcessState.STARTING, running=True),
        ProcessView(ProcessState.UNKNOWN, running=None),
    ],
)
def test_what_is_not_reported(setup: _Setup, view: ProcessView) -> None:
    assert setup.look(view, times=20) == 0


def test_an_unknown_state_between_two_looks_keeps_the_first(setup: _Setup) -> None:
    view = _gone()
    setup.look(view)
    setup.look(ProcessView(ProcessState.UNKNOWN, running=None))

    assert setup.look(view) == 1


def test_a_fault_in_one_look_is_logged_and_the_others_go_on(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    setup = _Setup(tmp_path, "paper", "live")
    setup.processes["paper"].view = OSError("disk")
    setup.processes["live"].view = _gone()

    setup.look(times=2)

    assert "Could not watch the trading process of paper" in caplog.text
    assert [message.split()[0] for _severity, _event, message in setup.notifier.sent] == ["LIVE"]


def test_the_thread_looks_again_after_a_fault_and_ends(setup: _Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watcher_module, "LOOK_SECONDS", 0.01)
    process = setup.processes["paper"]
    process.view = OSError("disk")

    setup.watcher.start()
    seen = threading.Event()
    for _ in range(500):
        if process.looks > 2:
            break
        seen.wait(0.01)
    setup.watcher.close()

    assert process.looks > 2
    assert not _watchers()


def _watchers() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "watcher"]


def test_without_a_bot_no_thread_is_started(app: FastAPI) -> None:
    with TestClient(app):
        assert not _watchers()


def test_with_a_bot_the_dashboard_watches_until_it_closes(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    notifier = _Notifier()
    monkeypatch.setattr(
        app_module, "create_notifier", lambda _config, label: notifier if label == "DASHBOARD" else None
    )

    with TestClient(app):
        assert len(_watchers()) == 1

    assert not _watchers()
    assert notifier.closed
    assert notifier.sent == []
