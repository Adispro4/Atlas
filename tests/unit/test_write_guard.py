"""Tests of the guard that keeps tests out of the real research/, logs/ and data/ folders.

The events are handed to the classification function directly, so nothing is written.
"""

import os
from pathlib import Path

import pytest

from tests.write_guard import written_paths


_ROOT = Path(__file__).resolve().parents[2]
_REPORT = str(_ROOT / "research" / "reports" / "r.html")
_LOCK = str(_ROOT / "data" / "historical" / "STK" / "AAPL" / "1 day" / ".lock")


@pytest.mark.parametrize(
    "args",
    [
        (_REPORT, "w", 0),
        (_REPORT, "ab", 0),
        (_REPORT, "r+", 0),
        (os.fsencode(_REPORT), "x", 0),
        (Path(_REPORT), "w", 0),
        (_REPORT, None, os.O_WRONLY),
        (_REPORT, None, os.O_RDWR | os.O_CREAT),
    ],
)
def test_opening_to_write_is_caught(args: tuple[object, ...]) -> None:
    assert written_paths("open", args) == [_REPORT]


@pytest.mark.parametrize(
    "args",
    [(_REPORT, "r", 0), (_REPORT, "rb", 0), (_REPORT, None, os.O_RDONLY), (7, "w", 0)],
)
def test_reading_and_file_descriptors_are_not_caught(args: tuple[object, ...]) -> None:
    assert written_paths("open", args) == []


@pytest.mark.parametrize(
    "path",
    [
        str(_ROOT / "research.py"),
        str(_ROOT / "src" / "data" / "new.py"),
        str(_ROOT / "logs_old" / "a.log"),
        str(_ROOT / "research" / ".." / "docs" / "a.md"),
    ],
)
def test_a_path_outside_is_not_caught(path: str) -> None:
    assert written_paths("open", (path, "w", 0)) == []


def test_a_path_outside_the_repository_is_not_caught(tmp_path: Path) -> None:
    assert written_paths("open", (str(tmp_path / "data" / "a.db"), "w", 0)) == []


def test_a_relative_path_is_resolved_against_the_working_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(_ROOT)
    assert written_paths("open", ("research/reports/r.html", "w", 0)) == [_REPORT]
    monkeypatch.chdir(tmp_path)
    assert written_paths("open", ("research/reports/r.html", "w", 0)) == []


def test_folders_and_files_that_are_made_moved_or_removed(tmp_path: Path) -> None:
    new = str(_ROOT / "research" / "no_such_folder")
    existing = str(_ROOT / "tests")
    assert written_paths("os.mkdir", (new, 0o777, -1)) == [new]
    assert written_paths("os.mkdir", (existing, 0o777, -1)) == []
    assert written_paths("os.rename", (str(tmp_path / "a"), _REPORT, -1, -1)) == [_REPORT]
    assert written_paths("os.rename", (_REPORT, str(tmp_path / "a"), -1, -1)) == [_REPORT]
    assert written_paths("os.remove", (new, -1)) == []  # nothing there to remove


@pytest.mark.parametrize(
    "database",
    [_REPORT, Path(_REPORT), os.fsencode(_REPORT), Path(_REPORT).as_uri(), Path(_REPORT).as_uri() + "?mode=rw"],
)
def test_sqlite_connections_that_can_write_are_caught(database: object) -> None:
    assert written_paths("sqlite3.connect", (database,)) == [_REPORT]


@pytest.mark.parametrize(
    "database",
    [Path(_REPORT).as_uri() + "?mode=ro", ":memory:", "file::memory:?cache=shared", "file:x?mode=memory", "", 3],
)
def test_sqlite_reads_and_memory_are_not_caught(database: object) -> None:
    assert written_paths("sqlite3.connect", (database,)) == []


def test_only_the_price_store_lock_files_are_let_through() -> None:
    other = str(_ROOT / "data" / ".run_window_paper.lock")
    assert written_paths("open", (_LOCK, None, os.O_RDWR | os.O_CREAT)) == []
    assert written_paths("open", (other, None, os.O_RDWR | os.O_CREAT)) == [other]


def test_an_unrelated_event_is_ignored() -> None:
    assert written_paths("os.chmod", (_REPORT, 0o644, -1)) == []
