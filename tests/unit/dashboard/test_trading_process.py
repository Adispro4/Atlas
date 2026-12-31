"""What the dashboard makes of a trading process, and what it lets the operator do with it.

Small scripts stand in for ``live.py``, the test holds the trading lock itself, and
``_Client`` answers in place of the API. Real processes are in ``tests/e2e``.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
import time_machine

from src.core.live_api import create_token
from src.core.run_window import trading_lock
from src.dashboard import trading_process
from src.dashboard.actions import ActionFailed, ActionRefused
from src.dashboard.live_client import NoAnswerError
from src.dashboard.settings import load_settings
from src.dashboard.store import AccountState, RunState
from src.dashboard.trading_process import ProcessState, TradingProcess
from tests.unit.dashboard.trading_helpers import live_state, strategy, write_accounts


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from src.core.live_api import LiveState
    from src.dashboard.settings import Account, Settings


_WAITS = "import time\ntime.sleep(120)\n"


class _Client:
    """Stands for the API. ``state`` is the answer, or ``None`` for no answer."""

    def __init__(self) -> None:
        self.answer: LiveState | None = None
        self.sent: list[str] = []

    def state(self) -> LiveState:
        if self.answer is None:
            raise NoAnswerError("nothing")
        return self.answer

    def stop(self) -> str:
        self.sent.append("stop")
        return "Trading stops."

    def remove(self, name: str) -> str:
        self.sent.append(f"remove {name}")
        return "Removed."


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Account:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path)
    settings: Settings = load_settings(tmp_path / "config" / "dashboard.yaml")
    return settings.accounts[0]


class _Made:
    """Makes trading processes with a fake API, and ends their children."""

    def __init__(self, account: Account, folder: Path) -> None:
        self.account, self.folder, self.made = account, folder, []

    def __call__(self, script: str = _WAITS, *, live: bool = False, account: Account | None = None) -> TradingProcess:
        path = self.folder / f"fake_live_{len(self.made)}.py"
        path.write_text(script, encoding="utf-8")
        process = TradingProcess(
            account or self.account, time_zone=ZoneInfo("Europe/London"), allow_live_start=live, script=path
        )
        process.client = _Client()  # type: ignore[assignment]
        self.made.append(process)
        return process


@pytest.fixture
def make(account: Account, tmp_path: Path) -> Iterator[_Made]:
    made = _Made(account, tmp_path)
    yield made
    for process in made.made:
        child = process._child
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()


def _log(account: Account, *records: tuple[str, str], when: datetime | None = None) -> None:
    account.log_file.parent.mkdir(parents=True, exist_ok=True)
    stamp = (when or datetime.now(UTC)).isoformat()
    account.log_file.write_text(
        "".join(json.dumps({"timestamp": stamp, "level": level, "message": text}) + "\n" for level, text in records),
        encoding="utf-8",
    )


def _ended(process: TradingProcess) -> None:
    assert process._child is not None
    process._child.wait(timeout=30)


def _state(process: TradingProcess) -> ProcessState:
    return process.look(fresh=True).state


def test_stopped_and_halted(make: _Made, account: Account) -> None:
    process = make()

    view = process.look()
    assert (view.state, view.running, view.problem) == (ProcessState.STOPPED, False, None)

    account.kill_switch_file.write_text("", encoding="utf-8")
    assert _state(process) is ProcessState.HALTED
    assert process.look().running is False


def test_the_state_of_the_last_second_is_used_again(make: _Made, account: Account) -> None:
    process = make()
    assert process.look().state is ProcessState.STOPPED
    account.kill_switch_file.write_text("", encoding="utf-8")

    assert process.look().state is ProcessState.STOPPED
    assert _state(process) is ProcessState.HALTED


def test_unknown_if_the_files_cannot_be_read(make: _Made, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trading_process, "account_state", lambda _: AccountState(RunState.UNKNOWN, None))

    view = make().look()

    assert (view.state, view.running) == (ProcessState.UNKNOWN, None)


def test_starting_until_the_lock_is_taken(make: _Made) -> None:
    process = make()

    assert "starting" in process.start()

    view = process.look(fresh=True)
    assert (view.state, view.running) == (ProcessState.STARTING, True)
    with pytest.raises(ActionRefused, match="Its state is: starting"):
        process.start()


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({}, ProcessState.RUNNING),
        ({"status": "stopping"}, ProcessState.STOPPING),
        ({"status": "kill switch"}, ProcessState.CLOSING),
        ({"connection": {"connected": False, "since": "2026-03-02T10:00:00+00:00"}}, ProcessState.NO_CONNECTION),
    ],
)
def test_what_a_running_process_says(make: _Made, answer: dict[str, object], expected: ProcessState) -> None:
    process = make()
    process.client.answer = live_state(**answer)  # type: ignore[attr-defined]

    with trading_lock("paper"):
        view = process.look()

    assert (view.state, view.running) == (expected, True)
    assert view.live is not None


def test_halted_while_running_is_closing_with_and_without_an_answer(make: _Made, account: Account) -> None:
    process = make()
    account.kill_switch_file.write_text("", encoding="utf-8")

    with trading_lock("paper"):
        assert _state(process) is ProcessState.CLOSING
        process.client.answer = live_state()  # type: ignore[attr-defined]
        assert _state(process) is ProcessState.CLOSING


def test_without_a_token_it_is_starting_or_stopping(make: _Made) -> None:
    process = make()

    with trading_lock("paper"):
        assert _state(process) is ProcessState.STARTING
        process.client.answer = live_state()  # type: ignore[attr-defined]
        assert _state(process) is ProcessState.RUNNING
        process.client.answer = None  # type: ignore[attr-defined]
        assert _state(process) is ProcessState.STOPPING


def test_busy_for_a_moment_is_not_the_same_as_not_responding(make: _Made, account: Account) -> None:
    process = make()
    create_token(account.state_db)
    process.client.answer = live_state()  # type: ignore[attr-defined]
    start = datetime.now(UTC)

    with trading_lock("paper"), time_machine.travel(start, tick=False) as clock:
        assert _state(process) is ProcessState.RUNNING
        process.client.answer = None  # type: ignore[attr-defined]
        assert _state(process) is ProcessState.RUNNING, "it has answered before, so it may only be busy"
        clock.shift(timedelta(seconds=9))
        assert _state(process) is ProcessState.RUNNING
        clock.shift(timedelta(seconds=2))
        assert _state(process) is ProcessState.SILENT
        with pytest.raises(ActionRefused, match="does not respond"):
            process.stop()
        process.client.answer = live_state()  # type: ignore[attr-defined]
        assert _state(process) is ProcessState.RUNNING


def test_a_dashboard_that_was_started_later_finds_a_silent_process_starting_first(
    make: _Made, account: Account
) -> None:
    create_token(account.state_db)
    with trading_lock("paper"), time_machine.travel(datetime.now(UTC), tick=False) as clock:
        later = make()
        assert _state(later) is ProcessState.STARTING
        clock.shift(timedelta(seconds=11))
        assert _state(later) is ProcessState.SILENT

        later.client.answer = live_state(strategy())  # type: ignore[attr-defined]
        assert _state(later) is ProcessState.RUNNING


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("print('ModuleNotFoundError: no ibapi'); raise SystemExit(1)", "ModuleNotFoundError: no ibapi"),
        ("raise SystemExit(3)", "It ended with exit code 3 and said nothing."),
        ("raise SystemExit(0)", None),
    ],
)
def test_why_a_start_failed_from_its_output(make: _Made, script: str, expected: str | None) -> None:
    process = make(script)
    process.start()
    _ended(process)

    view = process.look(fresh=True)

    assert (view.state, view.problem) == (ProcessState.STOPPED, expected)


def test_why_a_start_failed_from_its_log(make: _Made, account: Account) -> None:
    _log(account, ("CRITICAL", "an old failure"), when=datetime.now(UTC) - timedelta(days=1))
    process = make("raise SystemExit(1)")
    process.start()
    _ended(process)
    assert process.look(fresh=True).problem == "It ended with exit code 1 and said nothing."

    _log(account, ("CRITICAL", "TWS does not answer"), ("INFO", "bye"), when=datetime.now(UTC) + timedelta(seconds=1))
    assert process.look(fresh=True).problem == "TWS does not answer"


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        ([("INFO", "Starting live system (mode=paper)"), ("INFO", "Live system stopped")], None),
        ([("CRITICAL", "TWS was not back"), ("INFO", "Live system stopped")], None),
        ([("INFO", "Starting live system"), ("INFO", "a run")], "without saying why"),
        ([("INFO", "Starting live system"), ("CRITICAL", "the kill switch"), ("INFO", "x")], "the kill switch"),
        ([("CRITICAL", "of the run before"), ("INFO", "Starting live system")], "without saying why"),
        ([], None),
    ],
)
def test_why_a_process_that_somebody_else_started_ended(
    make: _Made, account: Account, records: list[tuple[str, str]], expected: str | None
) -> None:
    _log(account, *records)

    problem = make().look().problem

    assert problem is None if expected is None else expected in str(problem)


def test_records_that_are_cut_in_two_are_skipped(make: _Made, account: Account) -> None:
    _log(account, ("INFO", "Starting live system"), ("CRITICAL", "broken off"))
    whole = account.log_file.read_text(encoding="utf-8")
    account.log_file.write_text('ng live system"}\n' + whole + '{"level": "INFO", "mess', encoding="utf-8")

    assert make().look().problem == "broken off"


def test_only_the_end_of_a_long_log_is_read(make: _Made, account: Account, monkeypatch: pytest.MonkeyPatch) -> None:
    _log(account, ("INFO", "Starting live system"), ("INFO", "Live system stopped"))
    monkeypatch.setattr(trading_process, "_TAIL_BYTES", 40)

    assert make().look().problem is None  # the one record that is left is cut in two


def test_a_log_that_cannot_be_read(make: _Made, account: Account) -> None:
    account.log_file.mkdir(parents=True)

    view = make().look()

    assert (view.state, view.problem) == (ProcessState.STOPPED, None)


def test_live_start_is_switched_off_until_it_is_enabled(tmp_path: Path, make: _Made) -> None:
    live = load_settings(tmp_path / "config" / "dashboard.yaml").accounts[1]

    with pytest.raises(ActionRefused, match="allow_live_start"):
        make(account=live).start()
    with pytest.raises(ActionRefused, match="allow_live_start"):
        make(account=live).restart()
    assert "starting" in make(account=live, live=True).start()


def test_start_is_refused_when_halted(make: _Made, account: Account) -> None:
    account.kill_switch_file.write_text("", encoding="utf-8")

    with pytest.raises(ActionRefused, match="by hand"):
        make().start()


def test_start_is_refused_with_a_wrong_config(make: _Made, account: Account) -> None:
    account.config_path.write_text("ibkr: {trading_mode: nonsense}", encoding="utf-8")
    process = make()

    with pytest.raises(ActionRefused, match="would not start with this config"):
        process.start()
    assert process._child is None


def test_start_gives_the_config_and_no_dev_mode_to_the_script(
    make: _Made, account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEV_MODE", "true")
    process = make("import os, sys\nprint(sys.argv[1:], 'DEV_MODE' in os.environ)\n")
    process.start()
    _ended(process)

    output = (account.log_dir / "start_paper.txt").read_text(encoding="utf-8")

    assert f"['--config', {str(account.config_path)!r}] False" in output
    assert os.environ["DEV_MODE"] == "true"


def test_a_script_that_cannot_be_started(make: _Made, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trading_process.sys, "executable", "/nowhere/python")

    with pytest.raises(ActionRefused, match="could not be started"):
        make().start()


def test_stop_needs_a_process(make: _Made) -> None:
    process = make()

    with pytest.raises(ActionRefused, match="Trading does not run"):
        process.stop()

    process.client.answer = live_state()  # type: ignore[attr-defined]
    with trading_lock("paper"):
        assert process.stop() == "Trading stops."
    assert process.client.sent == ["stop"]  # type: ignore[attr-defined]


def test_restart_stops_and_starts_the_next_one_waiting(make: _Made, account: Account) -> None:
    process = make("import sys\nprint(sys.argv[3:])\n")
    process.client.answer = live_state()  # type: ignore[attr-defined]

    with trading_lock("paper"):
        assert "stops and starts again" in process.restart()
    _ended(process)

    assert process.client.sent == ["stop"]  # type: ignore[attr-defined]
    output = (account.log_dir / "start_paper.txt").read_text(encoding="utf-8")
    assert "['--wait-for-previous', '300']" in output


def test_restart_of_a_stopped_account_starts_it(make: _Made) -> None:
    process = make()

    assert "Trading is starting" in process.restart()
    assert process.client.sent == []  # type: ignore[attr-defined]


def test_restart_is_refused_before_anything_is_stopped(make: _Made, account: Account) -> None:
    process = make()
    process.client.answer = live_state(busy_until=datetime(2026, 3, 2, 14, 40, tzinfo=UTC))  # type: ignore[attr-defined]

    with trading_lock("paper"):
        with pytest.raises(ActionRefused, match="Try again after 14:40"):
            process.restart()
        process.client.answer = live_state()  # type: ignore[attr-defined]
        account.config_path.write_text("ibkr: {trading_mode: nonsense}", encoding="utf-8")
        process.look(fresh=True)
        with pytest.raises(ActionRefused, match="would not start with this config"):
            process.restart()

    assert process.client.sent == []  # type: ignore[attr-defined]
    assert process._child is None


def test_restart_says_that_trading_was_stopped_if_it_cannot_start_again(
    make: _Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = make()
    process.client.answer = live_state()  # type: ignore[attr-defined]
    monkeypatch.setattr(trading_process.sys, "executable", "/nowhere/python")

    with trading_lock("paper"), pytest.raises(ActionFailed, match="was stopped, but does not start again"):
        process.restart()
    assert process.client.sent == ["stop"]  # type: ignore[attr-defined]


def test_a_second_click_is_refused_while_the_first_is_under_way(make: _Made) -> None:
    process = make()

    with process._changes():
        for command in (process.start, process.stop, process.restart):
            with pytest.raises(ActionRefused, match="under way"):
                command()
    assert "starting" in process.start()


def test_kill_switch_creates_the_file_and_its_folder(make: _Made, account: Account) -> None:
    account.kill_switch_file.parent.rename(account.kill_switch_file.parent.with_name("gone"))
    process = make()

    assert "nothing is closed" in process.trigger_kill_switch()
    assert account.kill_switch_file.exists()
    assert "nothing is closed" in process.trigger_kill_switch(), "a second time changes nothing"
    assert _state(process) is ProcessState.HALTED


def test_kill_switch_of_a_running_process(make: _Made, account: Account) -> None:
    process = make()

    with trading_lock("paper"):
        assert "closes all positions" in process.trigger_kill_switch()
    assert account.kill_switch_file.exists()


def test_kill_switch_that_cannot_be_written(make: _Made, account: Account, tmp_path: Path) -> None:
    (tmp_path / "blocked").write_text("a file, not a folder", encoding="utf-8")
    broken = TradingProcess(
        type(account)(**{**vars(account), "kill_switch_file": tmp_path / "blocked" / "KILLSWITCH_PAPER"}),
        time_zone=ZoneInfo("Europe/London"),
    )

    with pytest.raises(ActionFailed, match="Close the positions in TWS"):
        broken.trigger_kill_switch()


def test_remove_asks_the_process_only_about_what_it_runs(make: _Made) -> None:
    removed: list[str] = []

    class File:
        def drop(self, name: str, _stamp: str, _who: str) -> str:
            removed.append(name)
            return "Gone."

    process = make()
    assert process.remove_strategy("trend", File(), "s", "operator") == "Gone."  # type: ignore[arg-type]
    with trading_lock("paper"):
        with pytest.raises(ActionRefused, match="does not answer"):
            process.remove_strategy("trend", File(), "s", "operator")  # type: ignore[arg-type]
        process.client.answer = live_state(strategy("trend"))  # type: ignore[attr-defined]
        process.look(fresh=True)
        process.remove_strategy("trend", File(), "s", "operator")  # type: ignore[arg-type]
        process.remove_strategy("other", File(), "s", "operator")  # type: ignore[arg-type]

    assert process.client.sent == ["remove trend"]  # type: ignore[attr-defined]
    assert removed == ["trend", "trend", "other"]


_START = ("INFO", "Starting live system (mode=paper, host=127.0.0.1, port=7497)")
_END = ("INFO", "The trading process ends")


@pytest.mark.parametrize(
    ("records", "vanished"),
    [
        ((), False),
        ((_START,), True),
        ((_START, ("INFO", "Live system running.")), True),
        (((("INFO", "a long run whose start is out of sight")),), True),
        ((_START, ("INFO", "Live system stopped"), _END), False),
        ((_START, ("CRITICAL", "Refusing to start"), _END, ("WARNING", "Telegram alerts wait")), False),
        ((_START, _END, _START, ("INFO", "Live system running.")), True),
        ((_END, _START), True),
        ((("WARNING", "w"), ("CRITICAL", "c")), False),  # a log level that leaves out the telling lines
    ],
)
def test_vanished_is_a_run_that_did_not_say_that_it_ends(
    make: _Made, account: Account, records: tuple[tuple[str, str], ...], vanished: bool
) -> None:
    when = datetime.now(UTC) - timedelta(hours=1)
    _log(account, *records, when=when)

    view = make().look()

    assert (view.vanished, view.last_record) == (vanished, when if vanished else None)


def test_a_running_or_halted_process_has_not_vanished(make: _Made, account: Account) -> None:
    _log(account, _START)
    process = make()
    with trading_lock("paper"):
        assert process.look(fresh=True).vanished is False

    assert process.look(fresh=True).vanished is True
    account.kill_switch_file.write_text("", encoding="utf-8")
    assert process.look(fresh=True).vanished is False
