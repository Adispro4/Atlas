"""The lines of the log that belong to a signal (R36, R42)."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.core.logging import StructuredJSONFormatter
from src.dashboard.log_lines import MOST_LINES, read_log_lines
from tests.unit.dashboard.signal_helpers import log_record, write_log


if TYPE_CHECKING:
    from pathlib import Path


AT = datetime(2026, 3, 18, 13, 5, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
WINDOW = [(AT - MINUTE, AT + 5 * MINUTE)]
NAMES = ["trend", "AAPL"]


def _messages(log: Path, windows: list[tuple[datetime, datetime]] = WINDOW, names: list[str] = NAMES) -> list[str]:
    return [line.message for line in read_log_lines(log, windows, names).lines]


def test_only_lines_in_the_window_that_name_a_word(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    write_log(
        log,
        log_record(AT - 2 * MINUTE, "trend too early"),
        log_record(AT - MINUTE, "trend at the start"),
        log_record(AT, "trendy is another word"),
        log_record(AT, "my_trend is another strategy"),
        log_record(AT, "AAPL.L is another symbol"),
        log_record(AT, "Order for AAPL."),
        log_record(AT, "nothing of interest"),
        log_record(AT, "the key names it", strategy="trend"),
        log_record(AT + 5 * MINUTE, "trend at the end"),
        log_record(AT + 6 * MINUTE, "trend too late"),
    )

    assert _messages(log) == ["trend at the start", "Order for AAPL.", "trend at the end"]


def test_the_line_of_the_real_formatter_is_read(tmp_path: Path) -> None:
    record = logging.LogRecord("x", logging.WARNING, "a.py", 3, "trend: %s", ("careful",), None)
    log = tmp_path / "live_paper.jsonl"
    write_log(log, StructuredJSONFormatter().format(record))
    now = datetime.now(UTC)

    [line] = read_log_lines(log, [(now - MINUTE, now + MINUTE)], NAMES).lines

    assert (line.message, line.level, line.serious) == ("trend: careful", "Warning", True)


def test_no_error_trace_and_no_full_account_number(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    write_log(
        log,
        log_record(AT, "trend failed", "ERROR", exception="Traceback (most recent call last): SECRETPATH"),
        log_record(AT, "trend failed: Traceback (most recent call last):\n  File 'x.py'", "CRITICAL"),
        log_record(AT, "trend trades on DU1234567"),
    )

    lines = read_log_lines(log, WINDOW, NAMES).lines

    assert [line.message for line in lines] == ["trend failed", "trend failed:", "trend trades on DU\u2026567"]
    assert [line.level for line in lines] == ["Error", "Critical", "Info"]


def test_broken_lines_are_skipped(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    broken = [
        b"not json trend",
        b'{"timestamp": "garbage", "message": "trend"}',
        b'{"timestamp": "2026-03-18T13:05:00+00:00", "message": "trend cut',
        b"\xff\xfe trend",
        log_record(AT, "trend good").encode(),
        b'{"timestamp": "2026-03-18T13:05:00+00:00", "message": 5, "x": "trend"}',
    ]
    log.write_bytes(b"\n".join(broken) + b"\n")

    assert _messages(log) == ["trend good"]


def test_rotated_files_are_read_in_order(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    night = datetime(2026, 3, 18, 0, 0, tzinfo=UTC)
    write_log(tmp_path / "live_paper.jsonl.2026-03-01", log_record(night - timedelta(days=17), "trend long ago"))
    write_log(tmp_path / "live_paper.jsonl.2026-03-17", log_record(night - MINUTE / 2, "trend before midnight"))
    write_log(log, log_record(night + MINUTE / 2, "trend after midnight"))
    write_log(tmp_path / "live_paper.jsonl.bak", log_record(night, "trend in a copy"))

    assert _messages(log, [(night - MINUTE, night + MINUTE)]) == ["trend before midnight", "trend after midnight"]


def test_windows_that_overlap_show_a_line_once(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    write_log(log, log_record(AT, "trend once"), log_record(AT + 30 * MINUTE, "trend filled"))
    windows = [*WINDOW, (AT - MINUTE, AT + MINUTE), (AT + 29 * MINUTE, AT + 31 * MINUTE)]

    assert _messages(log, windows) == ["trend once", "trend filled"]


def test_no_log_gives_no_lines_and_no_note(tmp_path: Path) -> None:
    found = read_log_lines(tmp_path / "live_paper.jsonl", WINDOW, NAMES)

    assert (found.lines, found.notes) == ((), ())


def test_a_log_that_cannot_be_opened_is_said(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    log.mkdir()

    [note] = read_log_lines(log, WINDOW, NAMES).notes

    assert note.startswith("The log cannot be read")


def test_more_than_the_most_lines_are_left_out_and_said(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    write_log(log, *(log_record(AT, f"trend line {number}") for number in range(MOST_LINES + 1)))

    found = read_log_lines(log, WINDOW, NAMES)

    assert len(found.lines) == MOST_LINES
    assert "left out" in found.notes[0]


def test_exactly_the_most_lines_leave_nothing_out(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    write_log(log, *(log_record(AT, f"trend line {number}") for number in range(MOST_LINES)))

    assert read_log_lines(log, WINDOW, NAMES).notes == ()


def test_a_huge_log_is_searched_and_not_read_through(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    start = AT - timedelta(hours=10)
    filler = "x" * 180
    with log.open("w", encoding="utf-8") as handle:
        for number in range(200_000):
            at = start + timedelta(seconds=number * 0.36)
            handle.write(log_record(at, f"nothing {filler}") + "\n")
            if number == 100_000:
                handle.write(log_record(at, "trend in the middle") + "\n")
    assert log.stat().st_size > 50_000_000
    middle = start + timedelta(seconds=36_000)

    began = time.monotonic()
    found = read_log_lines(log, [(middle - MINUTE, middle + MINUTE)], NAMES)

    assert time.monotonic() - began < 0.5
    assert [line.message for line in found.lines] == ["trend in the middle"]
    assert found.notes == ()


def test_reading_stops_when_it_takes_too_long_and_says_so(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    write_log(log, *(log_record(AT, f"trend line {number}") for number in range(100)))
    ticks = iter(range(10_000))

    found = read_log_lines(log, WINDOW, NAMES, seconds=10, clock=lambda: float(next(ticks)))

    assert 0 < len(found.lines) < 100
    assert "took too long" in found.notes[0]
