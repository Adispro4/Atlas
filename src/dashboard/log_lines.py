"""Reading the logs: around given times for a signal (R36), and newest first for the Logs page.

A log file can be 50 MB, so it is never read whole: the start of a time is found
by halving, and reading stops after the end of it, after ``MOST_LINES`` lines or
after ``MOST_SECONDS``. ``src/core/logging.py`` writes one JSON object a line and
renames the file at midnight to ``name.jsonl.YYYY-MM-DD``.

The Logs page reads a file backwards from its end in blocks, with the same limits.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from datetime import time as Clock  # noqa: N812 - a time of day
    from zoneinfo import ZoneInfo


__all__: list[str] = [
    "LEVELS",
    "LogFile",
    "LogLine",
    "LogLines",
    "LogPage",
    "LogRecords",
    "PageLine",
    "find_log_files",
    "hide_account_numbers",
    "read_log_lines",
    "read_log_page",
    "read_log_records",
]

MOST_LINES = 200
MOST_SECONDS = 1.0
_LONGEST_LINE = 256 * 1024
_LONGEST_MESSAGE = 2000
_SEARCHED = 64 * 1024
"""Below this distance the rest is read line by line."""
_BLOCK = 64 * 1024
"""How much the Logs page reads at once, from the end."""
_LINES_TRIED = 50
"""How far to look for a line with a time, past broken ones."""
_LATE = timedelta(seconds=10)
"""Lines of two threads can be written a little out of order."""

_STAMP = re.compile(rb'"timestamp": "([0-9T:.+\-]{19,40})"')
_ROTATED = re.compile(r"\.(\d{4}-\d{2}-\d{2})$")
_ACCOUNT_NUMBER = re.compile(r"\b(DU|DF|U|F)\d{4,}(\d{3})\b")
_TRACE = "Traceback (most recent call last)"
_LEVELS = {"DEBUG": "Debug", "INFO": "Info", "WARNING": "Warning", "ERROR": "Error", "CRITICAL": "Critical"}
LEVELS: tuple[str, ...] = tuple(_LEVELS)
"""The levels of a log line, the least serious first."""
_ATLAS_LOG = re.compile(
    r"((?:live_(?:paper|live|dry_run)|research|dashboard)(?:-(?:[2-9]|[1-4]\d|50))?)\.jsonl(?:\.(\d{4}-\d{2}-\d{2}))?"
)
"""The names that ``live.py``, ``research.py`` and ``dashboard.py`` give their logs, also after midnight."""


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


def _read_window(
    files: list[tuple[date | None, Path]], start: datetime, end: datetime, reading: _Reading | _Collecting
) -> None:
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


def _scan(handle: BinaryIO, start: datetime, end: datetime, reading: _Reading | _Collecting) -> None:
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


# ── The incident reports ─────────────────────────────────────────────────


@dataclass(frozen=True)
class LogRecords:
    """Lines of a part of the log, the oldest first, as ``(time, level, message)``."""

    lines: tuple[tuple[datetime, str, str], ...]
    cut: bool
    """Not all of the part was read."""
    problem: str | None = None


class _Collecting:
    """The lines of one of *levels* or whose message starts with one of *starting*, or all of them."""

    def __init__(
        self, levels: frozenset[str], starting: tuple[str, ...], deadline: float, clock: Callable[[], float], most: int
    ) -> None:
        self.levels, self.starting = levels, starting
        self.words = [word.encode() for word in (*levels, *starting)]
        self.deadline, self.clock, self.most = deadline, clock, most
        self.found: list[tuple[datetime, str, str]] = []
        self.cut = False

    @property
    def over(self) -> bool:
        self.cut = self.cut or self.clock() > self.deadline
        return self.cut

    def take(self, raw: bytes, at: datetime) -> None:
        if self.words and not any(word in raw for word in self.words):
            return
        try:
            record = json.loads(raw)
            message, level = record["message"], str(record.get("level", ""))
            if not isinstance(message, str):
                return
        except (ValueError, KeyError, TypeError, RecursionError):
            return
        message = hide_account_numbers(message.partition(_TRACE)[0].rstrip())
        if self.words and level not in self.levels and not message.startswith(self.starting or ("\0",)):
            return
        if len(self.found) >= self.most:
            self.cut = True
            return
        if len(message) > _LONGEST_MESSAGE:
            message = f"{message[:_LONGEST_MESSAGE]} (cut)"
        self.found.append((at, level[:20], message))


def read_log_records(
    log_file: Path,
    start: datetime,
    end: datetime,
    *,
    levels: frozenset[str] = frozenset(),
    starting: tuple[str, ...] = (),
    most: int = 2000,
    seconds: float = 2.0,
    clock: Callable[[], float] = time.monotonic,
) -> LogRecords:
    """The lines from *start* to *end* of one of *levels* or beginning with one of *starting*.

    Without both, every line. At most *most* lines and *seconds* are used, which ``cut`` says.
    """
    reading = _Collecting(levels, starting, clock() + seconds, clock, most)
    try:
        files = _files(log_file)
        if not files:
            return LogRecords((), cut=False, problem="There is no log file.")
        _read_window(files, start, end, reading)
    except OSError as exc:
        return LogRecords(tuple(reading.found), cut=True, problem=f"The log cannot be read: {type(exc).__name__}.")
    return LogRecords(tuple(reading.found), reading.cut)


# ── The Logs page ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LogFile:
    """A log that Atlas wrote. ``day`` is ``None`` for the file that is still written to."""

    name: str
    day: date | None
    path: Path


@dataclass(frozen=True)
class PageLine:
    """One line of the Logs page."""

    at: datetime
    level: str
    serious: bool
    message: str
    trace_left_out: bool


@dataclass(frozen=True)
class LogPage:
    """Up to ``MOST_LINES`` lines, the newest first."""

    lines: tuple[PageLine, ...]
    older: int | None
    """Where to go on for older lines, as *before*. ``None`` at the start of the file."""
    unreadable: int
    """Lines that are not whole lines of the log, and are left out."""
    notes: tuple[str, ...]
    bytes_read: int


def find_log_files(folder: Path) -> list[LogFile]:
    """The logs of Atlas directly in *folder*: regular files only, no links."""
    found: list[LogFile] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                match = _ATLAS_LOG.fullmatch(entry.name)
                if match is None or not stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode):
                    continue
                try:
                    day = None if match[2] is None else date.fromisoformat(match[2])
                except ValueError:
                    continue
                found.append(LogFile(match[1], day, Path(entry.path)))
    except OSError:
        return []
    return found


class _Filter:
    """What the Logs page asks for, and what was found."""

    def __init__(self, zone: ZoneInfo, level: str | None, text: str, start: Clock | None, end: Clock | None) -> None:
        self.zone = zone
        self.rank = 0 if level is None else LEVELS.index(level)
        self.text = text.casefold()
        # A quick look at the bytes first. Other characters can be written in another way in JSON.
        plain = text.isascii() and text.isprintable() and '"' not in text and "\\" not in text
        self.bytes = text.lower().encode() if text and plain else b""
        self.start = start
        self.end = end
        self.found: list[PageLine] = []
        self.unreadable = 0

    def take(self, raw: bytes) -> None:
        raw = raw.rstrip(b"\r")
        if not raw or (self.bytes and self.bytes not in raw.lower()):
            return
        try:
            record = json.loads(raw)
            message = record["message"]
            at = datetime.fromisoformat(record["timestamp"])
            if not isinstance(message, str) or at.tzinfo is None:
                raise ValueError
        except (ValueError, KeyError, TypeError, RecursionError):
            self.unreadable += 1
            return
        level = str(record.get("level", ""))
        if (LEVELS.index(level) if level in LEVELS else 0) < self.rank or not self._at_this_time(at):
            return
        shown, trace, _ = message.partition(_TRACE)
        shown = hide_account_numbers(shown.rstrip())
        # The search looks at what is shown, so that it cannot find out what is hidden.
        if self.text not in shown.casefold():
            return
        if len(shown) > _LONGEST_MESSAGE:
            shown = f"{shown[:_LONGEST_MESSAGE]} (cut)"
        self.found.append(
            PageLine(
                at,
                _LEVELS.get(level, hide_account_numbers(level.capitalize()[:20])),
                level in ("WARNING", "ERROR", "CRITICAL"),
                shown,
                bool(trace) or "exception" in record,
            )
        )

    def _at_this_time(self, at: datetime) -> bool:
        """Whether the time of day fits. From 22:00 to 02:00 goes past midnight."""
        clock = at.astimezone(self.zone).time().replace(second=0, microsecond=0)
        if self.start is not None and self.end is not None and self.start > self.end:
            return clock >= self.start or clock <= self.end
        return (self.start is None or clock >= self.start) and (self.end is None or clock <= self.end)


def read_log_page(  # noqa: PLR0913 - one argument for each field of the form
    path: Path,
    *,
    zone: ZoneInfo,
    before: int | None = None,
    level: str | None = None,
    text: str = "",
    start: Clock | None = None,
    end: Clock | None = None,
    seconds: float = MOST_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> LogPage:
    """The newest lines of *path* that fit, read backwards from its end, or from the byte *before*.

    *level* shows that level and the more serious ones. *start* and *end* are times of day in *zone*.
    """
    wanted = _Filter(zone, level, text, start, end)
    try:
        with path.open("rb") as handle:
            older, size, late = _backwards(handle, before, wanted, clock() + seconds, clock)
    except FileNotFoundError:
        return LogPage((), None, 0, ("The file is no longer there.",), 0)
    except OSError as exc:
        return LogPage((), None, 0, (f"The log cannot be read: {type(exc).__name__}.",), 0)
    notes = ("Reading took too long, so this page stops early. Older lines goes on from here.",) if late else ()
    return LogPage(tuple(wanted.found), older, wanted.unreadable, notes, size)


def _backwards(
    handle: BinaryIO, before: int | None, wanted: _Filter, deadline: float, clock: Callable[[], float]
) -> tuple[int | None, int, bool]:
    """Feed *wanted* with whole lines, the last first. Returns where to go on, the bytes read, and if time ran out."""
    size = handle.seek(0, os.SEEK_END)
    position = size if before is None else max(min(before, size), 0)
    tail = b""  # the start of a line whose beginning is in the block before
    too_long = False
    unfinished = before is None  # a last line without its newline is still being written
    read = 0
    while position > 0:
        step = min(_BLOCK, position)
        position -= step
        handle.seek(position)
        data = handle.read(step) + tail
        read += step
        lines = data.split(b"\n")
        tail = lines[0]
        line_end = position + len(data)
        for number in range(len(lines) - 1, 0, -1):
            raw = lines[number]
            begins = line_end - len(raw)
            line_end = begins - 1
            if unfinished:
                unfinished = False
                continue
            if too_long or len(raw) > _LONGEST_LINE:
                too_long = False
                wanted.unreadable += 1
                continue
            wanted.take(raw)
            if len(wanted.found) >= MOST_LINES:
                return (begins if begins > 0 else None), read, False
        if len(tail) > _LONGEST_LINE:
            too_long, tail = True, b""
        if len(lines) > 1 and position > 0 and not too_long and clock() > deadline:
            return position + len(tail) + 1, read, True
    if too_long or len(tail) > _LONGEST_LINE:
        wanted.unreadable += 1
    elif not unfinished:
        wanted.take(tail)
    return None, read, False
