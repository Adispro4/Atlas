"""Lines of the log of an account that name a strategy or a symbol around given times (R36).

A log file can be 50 MB, so it is never read whole: the start of a time is found
by halving, and reading stops after the end of it, after ``MOST_LINES`` lines or
after ``MOST_SECONDS``. ``src/core/logging.py`` writes one JSON object a line and
renames the file at midnight to ``name.jsonl.YYYY-MM-DD``.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, BinaryIO


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path


__all__: list[str] = ["LogLine", "LogLines", "hide_account_numbers", "read_log_lines"]

MOST_LINES = 200
MOST_SECONDS = 1.0
_LONGEST_LINE = 256 * 1024
_LONGEST_MESSAGE = 2000
_SEARCHED = 64 * 1024
"""Below this distance the rest is read line by line."""
_LINES_TRIED = 50
"""How far to look for a line with a time, past broken ones."""
_LATE = timedelta(seconds=10)
"""Lines of two threads can be written a little out of order."""

_STAMP = re.compile(rb'"timestamp": "([0-9T:.+\-]{19,40})"')
_ROTATED = re.compile(r"\.(\d{4}-\d{2}-\d{2})$")
_ACCOUNT_NUMBER = re.compile(r"\b(DU|DF|U|F)\d{4,}(\d{3})\b")
_TRACE = "Traceback (most recent call last)"
_LEVELS = {"DEBUG": "Debug", "INFO": "Info", "WARNING": "Warning", "ERROR": "Error", "CRITICAL": "Critical"}


@dataclass(frozen=True)
class LogLine:
    """One line. The trace of an error is left out (R42)."""

    at: datetime
    level: str
    """A word, so that a warning is not told by colour alone."""
    serious: bool
    message: str


@dataclass(frozen=True)
class LogLines:
    lines: tuple[LogLine, ...]
    notes: tuple[str, ...]
    """What was left out, and what could not be read."""


class _Reading:
    """The state of one request: what was found, and when to give up."""

    def __init__(self, names: re.Pattern[str], words: list[bytes], deadline: float, clock: Callable[[], float]) -> None:
        self.names = names
        self.words = words
        self.deadline = deadline
        self.clock = clock
        self.found: list[LogLine] = []
        self.full = False
        self.late = False

    @property
    def over(self) -> bool:
        self.late = self.late or self.clock() > self.deadline
        return self.full or self.late

    def take(self, raw: bytes, at: datetime) -> None:
        if not any(word in raw for word in self.words):
            return
        line = _line(raw, at, self.names)
        if line is None:
            return
        if len(self.found) >= MOST_LINES:
            self.full = True
        else:
            self.found.append(line)


def hide_account_numbers(text: str) -> str:
    """*text* with each account number of IBKR cut to its letters and last three digits (R42)."""
    return _ACCOUNT_NUMBER.sub(lambda found: f"{found[1]}\u2026{found[2]}", text)


def read_log_lines(
    log_file: Path,
    windows: Iterable[tuple[datetime, datetime]],
    names: Sequence[str],
    *,
    seconds: float = MOST_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> LogLines:
    """The lines within *windows* whose message names one of *names* as a whole word, oldest first."""
    if not names:
        return LogLines((), ())
    either = "|".join(re.escape(name) for name in names)
    pattern = re.compile(rf"(?<![\w.-])(?:{either})(?![\w-]|\.\w)")
    reading = _Reading(pattern, [name.encode() for name in names], clock() + seconds, clock)
    notes: list[str] = []
    try:
        files = _files(log_file)
        for start, end in _merged(windows):
            _read_window(files, start, end, reading)
            if reading.over:
                break
    except OSError as exc:
        notes.append(f"The log cannot be read: {type(exc).__name__}.")
    if reading.full:
        notes.append(f"Only the first {MOST_LINES} lines are shown. More are left out.")
    elif reading.late:
        notes.append("Reading the log took too long, so lines may be left out.")
    return LogLines(tuple(reading.found), tuple(notes))


def _merged(windows: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Windows that overlap become one, so that no line shows twice."""
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _files(log_file: Path) -> list[tuple[date | None, Path]]:
    """The rotated files, oldest first, then the current one. The date of a file is its last day."""
    rotated: list[tuple[date | None, Path]] = []
    for path in log_file.parent.glob(f"{log_file.name}.*"):
        found = _ROTATED.search(path.name)
        if found is not None:
            try:
                rotated.append((date.fromisoformat(found[1]), path))
            except ValueError:
                continue
    rotated.sort()
    return [*rotated, (None, log_file)] if log_file.exists() else rotated


def _read_window(files: list[tuple[date | None, Path]], start: datetime, end: datetime, reading: _Reading) -> None:
    # The name has the day on the clock of the computer, which is at most a day from that of UTC.
    earliest = start.date() - timedelta(days=1)
    for day, path in files:
        if reading.over:
            return
        if day is not None and day < earliest:
            continue
        with path.open("rb") as handle:
            first = _next_stamp(handle)
            if first is None:
                continue
            if first > end:
                return  # later files are newer still
            _seek(handle, start)
            _scan(handle, start, end, reading)


def _scan(handle: BinaryIO, start: datetime, end: datetime, reading: _Reading) -> None:
    while not reading.over:
        raw = handle.readline(_LONGEST_LINE)
        if not raw:
            return
        at = _stamp(raw)
        if at is None or at < start:
            continue
        if at > end + _LATE:
            return
        if at <= end:
            reading.take(raw, at)


def _seek(handle: BinaryIO, start: datetime) -> None:
    """Put the file at a line shortly before *start*."""
    low, high = 0, handle.seek(0, 2)
    while high - low > _SEARCHED:
        middle = (low + high) // 2
        handle.seek(middle)
        handle.readline(_LONGEST_LINE)  # what is left of a line
        at = _next_stamp(handle)
        if at is None or at >= start:
            high = middle
        else:
            low = middle
    handle.seek(low)
    if low:
        handle.readline(_LONGEST_LINE)


def _next_stamp(handle: BinaryIO) -> datetime | None:
    for _ in range(_LINES_TRIED):
        raw = handle.readline(_LONGEST_LINE)
        if not raw:
            break
        if (at := _stamp(raw)) is not None:
            return at
    return None


def _stamp(raw: bytes) -> datetime | None:
    found = _STAMP.search(raw)
    if found is None:
        return None
    try:
        at = datetime.fromisoformat(found[1].decode())
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _line(raw: bytes, at: datetime, names: re.Pattern[str]) -> LogLine | None:
    """The line, if it is whole and its message names one of *names*."""
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(message := record.get("message"), str):
        return None
    message = message.partition(_TRACE)[0].rstrip()
    if names.search(message) is None:
        return None
    message = hide_account_numbers(message)
    if len(message) > _LONGEST_MESSAGE:
        message = f"{message[:_LONGEST_MESSAGE]} (cut)"
    level = str(record.get("level", ""))
    return LogLine(at, _LEVELS.get(level, level.capitalize()), level in ("WARNING", "ERROR", "CRITICAL"), message)
