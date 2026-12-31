"""The Logs page: a log file read backwards from its end (R36, R42)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from src.dashboard.log_lines import MOST_LINES, find_log_files, read_log_page


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient


AT = datetime(2026, 3, 18, 13, 0, tzinfo=UTC)
UTC_ZONE = ZoneInfo("UTC")


def _record(number: int, message: str, level: str = "INFO", **more: Any) -> str:
    at = (AT + timedelta(seconds=number)).isoformat()
    return json.dumps({"timestamp": at, "level": level, "message": message, **more})


def _write(path: Path, *lines: str, newline: str = "\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("".join(f"{line}{newline}" for line in lines).encode())
    return path


def _messages(path: Path, **asked: Any) -> list[str]:
    return [line.message for line in read_log_page(path, zone=UTC_ZONE, seconds=60, **asked).lines]


@pytest.fixture(scope="module")
def large(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A few MB, many blocks."""
    path = tmp_path_factory.mktemp("logs") / "live_paper.jsonl"
    lines = [_record(n, f"line {n} {'x' * (n % 97)}" + (" needle" if n % 1000 == 7 else "")) for n in range(30_000)]
    return _write(path, *lines)


def test_the_newest_lines_come_first_and_only_the_end_is_read(large: Path) -> None:
    page = read_log_page(large, zone=UTC_ZONE)

    assert [line.message.split()[1] for line in page.lines] == [str(n) for n in range(29_999, 29_799, -1)]
    assert page.unreadable == 0
    assert large.stat().st_size > 3_000_000
    assert page.bytes_read <= 128 * 1024


def test_older_pages_join_without_gap_or_repeat(large: Path) -> None:
    seen: list[str] = []
    before = None
    for _ in range(5):
        page = read_log_page(large, zone=UTC_ZONE, before=before, seconds=60)
        seen += [line.message.split()[1] for line in page.lines]
        before = page.older

    assert seen == [str(n) for n in range(29_999, 29_999 - 5 * MOST_LINES, -1)]


def test_search_finds_every_line_across_block_borders(large: Path) -> None:
    page = read_log_page(large, zone=UTC_ZONE, text="NEEDLE", seconds=60)

    assert [int(line.message.split()[1]) for line in page.lines] == list(range(29_007, 0, -1000))
    assert page.older is None


def test_running_out_of_time_says_so_and_goes_on_from_there(large: Path) -> None:
    ticks = iter([0.0, 0.0, 5.0])
    first = read_log_page(large, zone=UTC_ZONE, text="needle", seconds=1.0, clock=lambda: next(ticks, 5.0))
    rest = read_log_page(large, zone=UTC_ZONE, text="needle", before=first.older, seconds=60)

    assert first.older is not None
    assert "too long" in first.notes[0]
    numbers = [int(line.message.split()[1]) for line in (*first.lines, *rest.lines)]
    assert numbers == list(range(29_007, 0, -1000))


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_lines_longer_than_a_block_and_overlong_ones(tmp_path: Path, newline: str) -> None:
    log = _write(
        tmp_path / "a.jsonl",
        _record(1, "first"),
        _record(2, "long " + "y" * 150_000),
        _record(3, "far too long " + "z" * 600_000),
        _record(4, "last"),
        newline=newline,
    )

    page = read_log_page(log, zone=UTC_ZONE, seconds=60)

    assert [line.message[:4] for line in page.lines] == ["last", "long", "firs"]
    assert page.lines[1].message.endswith(" (cut)")
    assert page.unreadable == 1


def test_levels_from_one_up(tmp_path: Path) -> None:
    levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    log = _write(tmp_path / "a.jsonl", *(_record(n, level.lower(), level) for n, level in enumerate(levels)))

    assert _messages(log, level="WARNING") == ["critical", "error", "warning"]
    assert len(_messages(log)) == 5


def test_time_of_day_in_the_zone_also_past_midnight(tmp_path: Path) -> None:
    log = _write(tmp_path / "a.jsonl", *(_record(n * 3600, str(13 + n)) for n in range(11)))

    assert _messages(log, start=time(15), end=time(16)) == ["16", "15"]
    assert _messages(log, start=time(22), end=time(13)) == ["23", "22", "13"]
    london = [line.message for line in read_log_page(log, zone=ZoneInfo("Asia/Tokyo"), start=time(23)).lines]
    assert london == ["14"]


def test_broken_lines_are_counted_and_a_half_written_one_is_left_alone(tmp_path: Path) -> None:
    log = _write(
        tmp_path / "a.jsonl",
        "not json",
        "[1, 2]",
        json.dumps({"timestamp": "2026-03-18T13:00:00", "message": "no zone"}),
        json.dumps({"timestamp": AT.isoformat(), "message": 5}),
        "",
        _record(1, "good"),
    )
    with log.open("ab") as handle:
        handle.write(_record(2, "still being written")[:40].encode())

    page = read_log_page(log, zone=UTC_ZONE)

    assert [line.message for line in page.lines] == ["good"]
    assert page.unreadable == 4


def test_traces_and_account_numbers_are_hidden_also_from_the_search(tmp_path: Path) -> None:
    log = _write(
        tmp_path / "a.jsonl",
        _record(1, "Failed for DU1234567", "ERROR", exception="Traceback ... secret"),
        _record(2, "Oh\nTraceback (most recent call last):\n secret"),
    )

    page = read_log_page(log, zone=UTC_ZONE)

    assert [(line.message, line.trace_left_out) for line in page.lines] == [
        ("Oh", True),
        ("Failed for DU\u2026567", True),
    ]
    assert _messages(log, text="1234567") == []
    assert _messages(log, text="secret") == []
    assert _messages(log, text="DU\u2026567") == ["Failed for DU\u2026567"]


def test_a_missing_or_empty_file(tmp_path: Path) -> None:
    assert read_log_page(tmp_path / "gone", zone=UTC_ZONE).notes == ("The file is no longer there.",)
    assert read_log_page(_write(tmp_path / "empty"), zone=UTC_ZONE).lines == ()


def test_only_names_that_atlas_writes_are_logs(tmp_path: Path) -> None:
    wanted = [
        "live_paper.jsonl",
        "live_dry_run-2.jsonl.2026-03-01",
        "research-50.jsonl",
        "dashboard.jsonl.2026-03-01",
    ]
    other = [
        "live_other.jsonl",
        "research-1.jsonl",
        "research-51.jsonl",
        "live_paper.jsonl.2026-13-01",
        "live_paper.jsonl.bak",
        "xlive_paper.jsonl",
        ".env",
        "KILLSWITCH_PAPER",
    ]
    for name in wanted + other:
        (tmp_path / name).write_text("x")
    (tmp_path / "live_live.jsonl").mkdir()

    assert sorted(log.path.name for log in find_log_files(tmp_path)) == sorted(wanted)


def test_page_shows_the_chosen_file_and_day(client: TestClient, workspace: Path) -> None:
    logs = workspace / "logs"
    _write(logs / "live_paper.jsonl", _record(1, "newest <b>here</b> DU1234567", "ERROR"))
    _write(logs / "live_paper.jsonl.2026-03-17", _record(1, "the day before"))
    _write(logs / "research.jsonl", _record(1, "research speaks"))

    first = client.get("/system/logs").text
    past = client.get("/system/logs", params={"file": "live_paper:2026-03-17"}).text
    other = client.get("/system/logs", params={"file": "research", "level": "ERROR"}).text

    assert "newest &lt;b&gt;here&lt;/b&gt; DU\u2026567" in first
    assert "DU1234567" not in first
    assert "17 Mar 2026" in first
    assert "the day before" in past
    assert "newest" not in past.split("log-lines")[1]
    assert "No line matches these filters." in other


def test_page_links_to_older_lines(client: TestClient, workspace: Path) -> None:
    _write(workspace / "logs" / "live_paper.jsonl", *(_record(n, f"row {n}.") for n in range(MOST_LINES + 5)))

    first = client.get("/system/logs").text
    address = first.split('">Older lines</a>')[0].rsplit('href="', 1)[1].replace("&amp;", "&")
    second = client.get(address).text

    assert "row 5." in first
    assert "row 4." not in first
    assert "row 4." in second
    assert "row 5." not in second
    assert "Newest lines" in second


def test_page_without_any_log(client: TestClient) -> None:
    assert "No log has been written yet." in client.get("/system/logs").text


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({"file": "../config/config.yaml"}, 404),
        ({"file": "/etc/passwd"}, 404),
        ({"file": "live_paper/../../.env"}, 404),
        ({"file": "live_live"}, 404),
        ({"file": "live_paper:2020-01-01"}, 404),
        ({"file": "live_paper:../x"}, 404),
        ({"level": "LOUD"}, 400),
        ({"from": "25:00"}, 400),
        ({"to": "12:00+01:00"}, 400),
        ({"before": "-1"}, 400),
        ({"before": "x"}, 400),
    ],
)
def test_wrong_addresses_are_refused(client: TestClient, workspace: Path, params: dict[str, str], status: int) -> None:
    _write(workspace / "logs" / "live_paper.jsonl", _record(1, "hello"))

    assert client.get("/system/logs", params=params).status_code == status
