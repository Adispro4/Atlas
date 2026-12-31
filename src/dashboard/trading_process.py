"""The trading process of each account: how it is, and starting, stopping and halting it (R24 to R29, R33).

``live.py`` runs as a process of its own, which goes on when the dashboard is
closed. Whether it runs is judged by the lock that it holds, what it does by its
API, and why it ended by its log. The kill switch is a file that ``live.py``
looks for, so it needs none of these.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess  # noqa: TID251 - starts live.py as a process of its own
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core.errors import ConfigurationError
from src.core.live_api import read_token
from src.dashboard.actions import ActionFailed, ActionRefused
from src.dashboard.live_client import LiveClient, NoAnswerError
from src.dashboard.settings import check_account
from src.dashboard.store import RunState, account_state


if TYPE_CHECKING:
    from collections.abc import Iterable
    from zoneinfo import ZoneInfo

    from src.core.live_api import LiveState
    from src.dashboard.portfolio_file import PortfolioFile
    from src.dashboard.settings import Account


__all__: list[str] = ["ProcessState", "ProcessView", "TradingProcess"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_LIVE = Path(__file__).resolve().parents[2] / "live.py"

_OPENS_NOTHING = frozenset({"paused", "isolated", "disabled", "refused", "no_strategy"})
"""States of a strategy, as ``StrategyStatus`` names them, in which it cannot open a position."""
_FRESH_SECONDS = 1.0
"""Several parts of a page ask at the same time."""
_SILENT_AFTER = timedelta(seconds=10)
"""A process that is busy for a moment is not shown as one that does not answer."""
_RESTART_WAIT_SECONDS = 300
"""How long the new process waits for the old one to end."""
_TAIL_BYTES = 1 << 20
_REASON_CHARS = 1000
_FIRST_MESSAGE = "Starting live system"
_LAST_MESSAGE = "Live system stopped"
_END_MESSAGE = "The trading process ends"
"""``live.py`` writes it at every end that it lives to see, orderly or not."""


class ProcessState(StrEnum):
    """What a trading process does, in the words that a page shows."""

    STOPPED = "Stopped"
    STARTING = "Starting"
    RUNNING = "Running"
    NO_CONNECTION = "No connection to IBKR"
    STOPPING = "Stopping"
    CLOSING = "Kill switch: closing all positions"
    SILENT = "Not responding"
    HALTED = "Halted by the kill switch"
    UNKNOWN = "State unknown"


@dataclass(frozen=True)
class ProcessView:
    """The trading process of an account at one moment."""

    state: ProcessState
    running: bool | None
    """``None`` if it cannot be told."""
    live: LiveState | None = None
    """What the process says itself. ``None`` while it does not answer."""
    problem: str | None = None
    """Why it ended or did not start, if that was no orderly stop."""
    vanished: bool = False
    """It does not run, and the newest run in its log did not say that it ends: it was killed or the PC stopped."""
    last_record: datetime | None = None
    """The time of the last record of that run, if ``vanished``."""


class TradingProcess:
    """One for each account. Its methods can be called from several threads."""

    def __init__(
        self, account: Account, *, time_zone: ZoneInfo, allow_live_start: bool = False, script: Path = _LIVE
    ) -> None:
        self.account = account
        self.client = LiveClient(account)
        self._time_zone = time_zone
        self._allow_live_start = allow_live_start
        self._script = script
        self._output = account.log_dir / f"start_{account.mode}.txt"
        self._guard = threading.RLock()
        self._changing = threading.Lock()
        self._child: subprocess.Popen[bytes] | None = None
        self._launched_at: datetime | None = None
        self._answered = False
        """Whether the process that holds the lock has answered since it does."""
        self._stopping = False
        self._silent_since: datetime | None = None
        self._last: tuple[float, ProcessView] | None = None

    # ── How it is ────────────────────────────────────────────────────────

    def look(self, *, fresh: bool = False) -> ProcessView:
        """The state now, or that of the last second unless *fresh*."""
        with self._guard:
            if not fresh and self._last is not None and time.monotonic() - self._last[0] < _FRESH_SECONDS:
                return self._last[1]
            view = self._look()
            self._last = (time.monotonic(), view)
            return view

    def _look(self) -> ProcessView:
        files = account_state(self.account)
        halted = files.state is RunState.HALTED
        if files.process_running is None:
            return ProcessView(ProcessState.UNKNOWN, None)
        code = self._child.poll() if self._child is not None else None
        if files.process_running:
            if code is not None:
                self._child = None  # another one runs now, started by hand
            return self._look_at_running(halted=halted)

        self._answered = self._stopping = False
        self._silent_since = None
        if halted:
            return ProcessView(ProcessState.HALTED, running=False)
        if self._child is not None and code is None:
            return ProcessView(ProcessState.STARTING, running=True)  # it has not taken the lock yet
        records = _tail_records(self.account.log_file)
        vanished = _vanished(records)
        return ProcessView(
            ProcessState.STOPPED,
            running=False,
            problem=self._why_ended(code),
            vanished=vanished,
            last_record=max(_moment(record.get("timestamp")) for record in records) if vanished else None,
        )

    def _look_at_running(self, *, halted: bool) -> ProcessView:
        try:
            live = self.client.state()
        except NoAnswerError:
            return ProcessView(self._state_without_answer(halted=halted), running=True)
        self._answered, self._silent_since = True, None
        self._stopping = live.status == "stopping"
        if halted or live.status == "kill switch":
            state = ProcessState.CLOSING
        elif self._stopping:
            state = ProcessState.STOPPING
        elif not live.connection.connected:
            state = ProcessState.NO_CONNECTION
        else:
            state = ProcessState.RUNNING
        return ProcessView(state, running=True, live=live)

    def _state_without_answer(self, *, halted: bool) -> ProcessState:
        if halted:
            return ProcessState.CLOSING  # its API ends before the positions are closed
        if read_token(self.account.state_db) is None:
            return ProcessState.STOPPING if self._answered else ProcessState.STARTING
        if self._stopping:
            return ProcessState.STOPPING
        now = datetime.now(UTC)
        self._silent_since = self._silent_since or now
        if now - self._silent_since < _SILENT_AFTER:
            return ProcessState.RUNNING if self._answered else ProcessState.STARTING
        return ProcessState.SILENT

    def _why_ended(self, code: int | None) -> str | None:
        """Why the last process ended, unless it was stopped in the usual way or never ran."""
        if code == 0:
            return None
        if code is not None and self._launched_at is not None:
            reason = self._last_critical(since=self._launched_at) or _last_lines(self._output)
            return reason or f"It ended with exit code {code} and said nothing."
        if not (records := _tail_records(self.account.log_file)) or _ended_in_order(records):
            return None
        return self._last_critical() or "It ended without saying why, for example because the PC restarted."

    def _last_critical(self, since: datetime | None = None) -> str | None:
        """The last serious message of the newest run, or since a moment."""
        for record in reversed(_tail_records(self.account.log_file)):
            message = str(record.get("message", ""))
            if since is not None and _moment(record.get("timestamp")) < since:
                return None
            if record.get("level") == "CRITICAL":
                return message[:_REASON_CHARS]
            if since is None and message.startswith(_FIRST_MESSAGE):
                return None
        return None

    # ── Commands ─────────────────────────────────────────────────────────

    def start(self) -> str:
        """Start ``live.py``, unless it runs, is halted, or its config is wrong."""
        with self._changes():
            self._start(wait=False)
        return "Trading is starting. It takes up to a minute."

    def stop(self) -> str:
        """End trading in the usual orderly way."""
        with self._changes():
            return self._stop()

    def restart(self) -> str:
        """Stop, and start again as soon as the old process has ended, so that changes of the files count (R66)."""
        with self._changes():
            view = self.look(fresh=True)
            if view.live is not None and view.live.busy_until is not None:
                msg = (
                    "Trading is not interrupted around a morning run. "
                    f"Try again after {view.live.busy_until.astimezone(self._time_zone):%H:%M}."
                )
                raise ActionRefused(msg)
            if view.running is False:
                self._start(wait=False)
                return "Trading is starting. It takes up to a minute."
            self._check_start()  # rather than find out after the stop
            self._stop()
            try:
                self._start(wait=True)
            except ActionRefused as exc:
                msg = f"Trading was stopped, but does not start again. {exc}"
                raise ActionFailed(msg) from exc
        return "Trading stops and starts again. It takes a minute or two. Stops and targets stay at IBKR."

    def trigger_kill_switch(self) -> str:
        """Create the file that ``live.py`` looks for twice a second. Only the operator deletes it (R27)."""
        path = self.account.kill_switch_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError as exc:
            msg = f"The file {path} could not be created: {exc}. Close the positions in TWS."
            raise ActionFailed(msg) from exc
        logger.critical("The kill switch of %s was triggered in the dashboard", self.account.mode, extra=_DOMAIN)
        if self.look(fresh=True).running is False:
            return "Trading does not run, so nothing is closed. Atlas does not start again until you delete the file."
        return "The kill switch is on. Atlas cancels all orders and closes all positions."

    def remove_strategy(self, name: str, file: PortfolioFile, stamp: str, who: str) -> str:
        """Stop running a release that holds nothing, and take it out of the portfolio file."""
        view = self.look(fresh=True)
        if view.running is not False:
            if view.live is None:
                msg = "The trading process does not answer, so nobody knows whether it still trades this. Try again."
                raise ActionRefused(msg)
            if any(strategy.name == name for strategy in view.live.strategies):
                self.client.remove(name)
        return file.drop(name, stamp, who)

    def not_paused(self, names: Iterable[str]) -> dict[str, str]:
        """Those of *names* that may open positions now, each with a sentence (R31).

        While Atlas is stopped nothing trades, and the next start pauses each
        active strategy whose weight or limits changed. So none is in the way then.
        """
        names = list(names)
        if not names:
            return {}
        view = self.look(fresh=True)
        if view.running is False:
            return {}
        if view.live is None:
            return dict.fromkeys(names, "the trading process does not answer, so nobody knows whether it is paused")
        states = {status.name: status.state for status in view.live.strategies}
        # One that is not listed was added after the start, so it does not trade yet.
        return {name: "it is not paused" for name in names if name in states and states[name] not in _OPENS_NOTHING}

    # ── Parts of commands ────────────────────────────────────────────────

    def _changes(self) -> _OneChange:
        return _OneChange(self._changing)

    def _check_start(self) -> None:
        if self.account.mode == "live" and not self._allow_live_start:
            msg = (
                "Starting live trading from the dashboard is switched off. "
                "You can enable it with allow_live_start in config/dashboard.yaml."
            )
            raise ActionRefused(msg)
        if self.account.kill_switch_file.exists():
            msg = (
                "The kill switch has halted this account. Check positions and orders at IBKR, "
                f"then delete {self.account.kill_switch_file} by hand."
            )
            raise ActionRefused(msg)
        try:
            check_account(self.account.config_path)
        except ConfigurationError as exc:
            msg = f"Atlas would not start with this config. {exc}"
            raise ActionRefused(msg) from exc

    def _start(self, *, wait: bool) -> None:
        self._check_start()
        if not wait and (running := self.look(fresh=True)).running is not False:
            msg = f"Trading cannot be started now. Its state is: {running.state.lower()}."
            raise ActionRefused(msg)
        command = [sys.executable, str(self._script), "--config", str(self.account.config_path)]
        if wait:
            command += ["--wait-for-previous", str(_RESTART_WAIT_SECONDS)]
        environment = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        environment.pop("DEV_MODE", None)  # it would write the whole log into the output as well
        options: dict[str, Any] = {"start_new_session": True}
        if sys.platform == "win32":
            options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        try:
            self._output.parent.mkdir(parents=True, exist_ok=True)
            with self._output.open("wb") as output:
                child = subprocess.Popen(  # noqa: S603 - a list, and no shell
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    env=environment,
                    **options,
                )
        except OSError as exc:
            msg = f"live.py could not be started: {exc}"
            raise ActionRefused(msg) from exc
        with self._guard:
            self._child, self._launched_at, self._last = child, datetime.now(UTC), None

    def _stop(self) -> str:
        view = self.look(fresh=True)
        if view.running is False:
            msg = "Trading does not run."
            raise ActionRefused(msg)
        if view.state is ProcessState.SILENT:
            msg = (
                "The trading process does not respond, so it cannot stop in an orderly way. The kill switch does "
                "not need its answer. Or end the process live.py in the Task Manager: stops and targets stay at IBKR."
            )
            raise ActionRefused(msg)
        answer = self.client.stop()
        with self._guard:
            self._stopping, self._last = True, None
        return answer


class _OneChange:
    """Lets one start or stop at a time through, and refuses a second click."""

    def __init__(self, lock: threading.Lock) -> None:
        self._lock = lock

    def __enter__(self) -> None:
        if not self._lock.acquire(blocking=False):
            msg = "Another start or stop is under way."
            raise ActionRefused(msg)

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def _tail_records(path: Path) -> list[dict[str, Any]]:
    """The last records of a log, oldest first. Empty if it cannot be read."""
    found = []
    for line in _tail(path).splitlines():
        try:
            record = json.loads(line)
        except ValueError:  # the first line may be cut in two
            continue
        if isinstance(record, dict):
            found.append(record)
    return found


def _ended_in_order(records: list[dict[str, Any]]) -> bool:
    """Whether the newest run said at its end that it stopped as it should."""
    for record in reversed(records):
        message = str(record.get("message", ""))
        if message.startswith((_FIRST_MESSAGE, _LAST_MESSAGE)):
            return message == _LAST_MESSAGE
    return False


def _vanished(records: list[dict[str, Any]]) -> bool:
    """Whether the newest run ended without saying so.

    A log level above INFO leaves out the lines that say it, so without any line
    of that level nothing can be told.
    """
    if not any(record.get("level") in ("DEBUG", "INFO") for record in records):
        return False
    for record in reversed(records):
        message = str(record.get("message", ""))
        if message in (_END_MESSAGE, _LAST_MESSAGE):
            return False
        if message.startswith(_FIRST_MESSAGE):
            break
    return True


def _last_lines(path: Path) -> str:
    """The end of what was printed, such as an error before the log was open.

    After a restart, the process before may write once more to the emptied file, which leaves zero bytes in front.
    """
    return _tail(path).replace("\0", "").strip()[-_REASON_CHARS:]


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(max(stream.seek(0, os.SEEK_END) - _TAIL_BYTES, 0))
            return stream.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _moment(text: object) -> datetime:
    """The time of a record. One that cannot be read counts as old."""
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
