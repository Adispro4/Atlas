"""The queue of research work, with a small script instead of ``research.py``."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from src.core.file_lock import is_locked
from src.dashboard.actions import ActionRefused
from src.dashboard.jobs import RELEASE_GO_LIVE, RELEASE_RECHECK, UPDATE_PRICES, JobStatus
from src.dashboard.own_db import OwnDatabase
from src.dashboard.store import backtest_run_status
from tests.unit.dashboard.job_helpers import add, end_processes, job, make_queue, until, until_ended, until_said


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from src.dashboard.jobs import Job, JobQueue


_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OwnDatabase:
    monkeypatch.chdir(tmp_path)
    return OwnDatabase(tmp_path / "data" / "dashboard.sqlite")


@pytest.fixture
def queue(database: OwnDatabase) -> Iterator[JobQueue]:
    made = make_queue(database, kill_after_seconds=0.5)
    yield made
    end_processes(made)


def _statuses(queue: JobQueue, *ids: int) -> list[str]:
    return [job(queue, number).status.value for number in ids]


def test_one_at_a_time_in_the_order_of_the_queue(queue: JobQueue, tmp_path: Path) -> None:
    first = add(queue, "wait", str(tmp_path / "go1"))
    second = add(queue, "wait", str(tmp_path / "go2"))
    third = add(queue, "wait", str(tmp_path / "go3"))
    assert queue.to_front(third) == "It is next."
    assert [j.id for j in queue.queued()] == [third, first, second]

    queue.tick()

    assert _statuses(queue, first, second, third) == ["queued", "queued", "running"]
    (tmp_path / "go3").touch()
    until(queue, lambda: job(queue, first).status is JobStatus.RUNNING)
    assert job(queue, third).status is JobStatus.FINISHED
    assert job(queue, second).status is JobStatus.QUEUED


def test_the_limit_of_processes(database: OwnDatabase, tmp_path: Path) -> None:
    queue = make_queue(database, limit=2)
    try:
        ids = [add(queue, "wait", str(tmp_path / "go")) for _ in range(3)]
        queue.tick()
        queue.tick()
        assert _statuses(queue, *ids) == ["running", "running", "queued"]
        (tmp_path / "go").touch()
        assert until_ended(queue, ids[2]).status is JobStatus.FINISHED
    finally:
        end_processes(queue)


def test_progress_from_the_events_and_the_end(queue: JobQueue, tmp_path: Path) -> None:
    number = add(queue, "events", str(tmp_path / "go"))

    until(queue, lambda: job(queue, number).share == 0.5)

    running = job(queue, number)
    assert (running.status, running.run_id, running.progress_text) == (JobStatus.RUNNING, "abc123", "2026-02-02: 50%")
    assert queue.status_of_run("abc123") is JobStatus.RUNNING
    assert is_locked(queue.job_folder(number) / "lock")
    (tmp_path / "go").touch()
    done = until_ended(queue, number)
    assert (done.status, done.exit_code, done.error, done.result) == (JobStatus.FINISHED, 0, None, None)
    assert done.progress_text == "run abc123 finished"
    assert done.started_at is not None
    assert done.finished_at is not None


def test_a_half_line_waits_for_the_rest_and_the_last_line_counts(queue: JobQueue, tmp_path: Path) -> None:
    number = add(queue, "half", str(tmp_path / "go"))
    until_said(queue, number, '"te')
    queue.tick()
    assert job(queue, number).run_id is None

    (tmp_path / "go").touch()
    done = until_ended(queue, number)

    assert (done.run_id, done.progress_text, done.share) == ("half1", "whole", 0.25)
    assert done.result == '{"last": "no newline"}'


def test_one_json_object_is_the_result_and_a_log_line_is_not(queue: JobQueue) -> None:
    result = until_ended(queue, add(queue, "result"))
    log = until_ended(queue, add(queue, "log"))

    assert result.result is not None
    assert json.loads(result.result)["rows"] == 10
    assert log.result is None


@pytest.mark.parametrize(
    ("arguments", "code", "error"),
    [
        (("exit", "1"), 1, "something went wrong"),
        (("exit", "2"), 2, "something went wrong"),
        (("raise",), 1, "RuntimeError: boom"),
        (("failed-event",), 1, "--start is required"),
    ],
)
def test_a_job_that_fails_says_why(queue: JobQueue, arguments: tuple[str, ...], code: int, error: str) -> None:
    done = until_ended(queue, add(queue, *arguments))

    assert (done.status, done.exit_code) == (JobStatus.FAILED, code)
    assert done.error is not None
    assert error in done.error


def test_the_reason_is_kept_when_a_job_ends_before_it_was_read(queue: JobQueue) -> None:
    """A fast failure: its "failed" line and its end are seen in the same round of the queue."""
    number = add(queue, "failed-event")
    queue.tick()
    queue._processes[number].wait(timeout=30)
    queue.tick()

    assert job(queue, number).status is JobStatus.FAILED
    assert job(queue, number).error == "--start is required"


def test_a_killed_process_is_failed_with_its_last_lines(queue: JobQueue, tmp_path: Path) -> None:
    number = add(queue, "wait", str(tmp_path / "never"))
    until_said(queue, number, "waiting")

    os.kill(int((queue.job_folder(number) / "pid").read_text()), _KILL)
    done = until_ended(queue, number)

    assert (done.status, done.exit_code) == (JobStatus.FAILED, None)
    assert done.error is not None
    assert done.error.startswith("The process ended without a result, for example because the PC restarted")
    assert done.error.endswith("waiting")


@pytest.mark.parametrize(("mode", "code", "said"), [("cooperate", 3, "run coop stopped"), ("sleep", 130, "Stopped")])
def test_stop_interrupts_like_ctrl_c(queue: JobQueue, mode: str, code: int, said: str) -> None:
    number = add(queue, mode)
    until_said(queue, number, "start" if mode == "cooperate" else "sleeping")

    assert queue.stop(number) == "It was asked to stop."
    assert job(queue, number).status is JobStatus.STOPPING
    with pytest.raises(ActionRefused, match="already stopping"):
        queue.stop(number)
    done = until_ended(queue, number)

    assert (done.status, done.exit_code, done.error) == (JobStatus.STOPPED, code, None)
    assert any(said in line for line in queue.tail(number, 20))
    with pytest.raises(ActionRefused, match="already ended"):
        queue.stop(number)


def test_a_process_that_does_not_stop_can_be_ended(queue: JobQueue) -> None:
    number = add(queue, "ignore")
    until_said(queue, number, "ignoring")
    with pytest.raises(ActionRefused, match="only after"):
        queue.kill(number)
    queue.stop(number)
    assert not queue.can_kill(job(queue, number))

    time.sleep(1)
    queue.tick()
    assert job(queue, number).status is JobStatus.STOPPING
    assert queue.can_kill(job(queue, number))
    assert queue.kill(number) == "Its process was ended."
    done = until_ended(queue, number)

    assert (done.status, done.exit_code) == (JobStatus.STOPPED, None)
    assert not is_locked(queue.job_folder(number) / "lock")


def test_no_process_is_ended_by_number_once_the_lock_is_free(queue: JobQueue, monkeypatch: pytest.MonkeyPatch) -> None:
    number = add(queue, "ignore")
    until_said(queue, number, "ignoring")
    queue.stop(number)
    time.sleep(1)
    end_processes(queue)
    # The number in the pid file may now belong to another program.
    (queue.job_folder(number) / "pid").write_text(str(os.getpid()))
    killed: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, _signal: killed.append(pid))

    with pytest.raises(ActionRefused, match="already ended"):
        queue.kill(number)

    assert not killed


def test_a_waiting_job_is_taken_out_at_once(queue: JobQueue) -> None:
    number = add(queue, "result")

    assert queue.stop(number) == "It was taken out of the queue."
    queue.tick()

    done = job(queue, number)
    assert (done.status, done.started_at) == (JobStatus.STOPPED, None)
    assert not queue.output_file(number).exists()
    with pytest.raises(ActionRefused, match="waiting"):
        queue.to_front(number)


@pytest.mark.parametrize("action", ["stop", "kill", "to_front"])
def test_a_job_that_is_not_there(queue: JobQueue, action: str) -> None:
    for number in (0, -1, 99, 2**70):
        assert queue.get(number) is None
        with pytest.raises(ActionRefused, match="no such run"):
            getattr(queue, action)(number)


def test_a_later_queue_follows_a_running_job_to_its_end(database: OwnDatabase, queue: JobQueue, tmp_path: Path) -> None:
    number = add(queue, "events", str(tmp_path / "go"))
    waiting = add(queue, "result")
    until(queue, lambda: job(queue, number).share == 0.5)

    later = make_queue(database)
    try:
        later.tick()
        assert _statuses(later, number, waiting) == ["running", "queued"]
        (tmp_path / "go").touch()
        assert until_ended(later, number).status is JobStatus.FINISHED
        assert until_ended(later, waiting).status is JobStatus.FINISHED
    finally:
        end_processes(later)


@pytest.mark.parametrize(("killed", "status"), [(False, JobStatus.FINISHED), (True, JobStatus.FAILED)])
def test_a_later_queue_closes_what_ended_in_between(
    database: OwnDatabase, queue: JobQueue, tmp_path: Path, killed: bool, status: JobStatus
) -> None:
    number = add(queue, "events", str(tmp_path / "go"))
    until_said(queue, number, "50%")
    if not killed:
        (tmp_path / "go").touch()
    else:
        os.kill(int((queue.job_folder(number) / "pid").read_text()), _KILL)
    queue._processes[number].wait(timeout=20)

    later = make_queue(database)
    later.tick()

    done = job(later, number)
    assert (done.status, done.run_id) == (status, "abc123")
    assert later.status_of_run("abc123") is status


def test_a_job_has_time_to_take_its_lock(database: OwnDatabase, queue: JobQueue) -> None:
    number = add(queue, "result")
    queue._update(number, status=JobStatus.RUNNING, started_at=datetime.now(UTC).isoformat())
    queue.tick()
    assert job(queue, number).status is JobStatus.RUNNING

    queue._update(number, started_at=(datetime.now(UTC) - timedelta(seconds=31)).isoformat())
    queue.tick()

    assert job(queue, number).status is JobStatus.FAILED


def test_a_process_that_never_takes_its_lock_is_ended(database: OwnDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    hanging = database.path.parent / "hanging.py"
    hanging.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr("src.dashboard.jobs._JOB_PROCESS", hanging)
    queue = make_queue(database, grace_seconds=0.2)
    try:
        number = add(queue, "result")
        done = until_ended(queue, number)
        assert done.status is JobStatus.FAILED
        assert queue._processes[number].wait(timeout=10) != 0
    finally:
        end_processes(queue)


def test_a_process_that_cannot_be_started(queue: JobQueue, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "executable", str(queue.folder / "no-python"))
    number = add(queue, "result")

    queue.tick()

    done = job(queue, number)
    assert done.status is JobStatus.FAILED
    assert done.error is not None
    assert done.error.startswith("It could not be started")


def test_only_known_kinds_and_single_lines(queue: JobQueue) -> None:
    with pytest.raises(ActionRefused, match="no work of the kind"):
        queue.add("shell", "x", [], None)
    for argument in ("a\nb", "a\rb", "a\0b"):
        with pytest.raises(ActionRefused, match="one line"):
            add(queue, argument)
    with pytest.raises(ValueError, match="belong together"):
        add(queue, "cat", "{input}")
    with pytest.raises(ValueError, match="belong together"):
        add(queue, "result", input_text="x")
    assert queue.queued() == []


def test_an_input_file_takes_the_place_of_the_placeholder(queue: JobQueue) -> None:
    number = add(queue, "cat", "{input}", input_text='{"from": "the request"}')

    done = until_ended(queue, number)

    assert done.arguments == ("cat", str(queue.job_folder(number) / "input.txt"))
    assert done.result == '{"from": "the request"}'


def test_a_folder_of_an_earlier_database_is_emptied(queue: JobQueue) -> None:
    left = queue.folder / "1"
    left.mkdir(parents=True)
    (left / "exit.json").write_text('{"code": 0}')

    number = add(queue, "exit", "4")

    assert number == 1
    assert until_ended(queue, number).exit_code == 4


def _link(link: Path, folder: Path) -> None:
    """A link to *folder*. On Windows a junction, because a symbolic link needs special rights there."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(folder), str(link))
    else:
        link.symlink_to(folder, target_is_directory=True)


def test_clean_up_removes_old_rows_and_only_folders_of_jobs(database: OwnDatabase, tmp_path: Path) -> None:
    queue = make_queue(database, keep_jobs=2, keep_days=90)
    ids = [add(queue, "result") for _ in range(4)]
    waiting = add(queue, "result")
    for number in ids:
        queue.stop(number)
    queue._update(ids[2], finished_at=(datetime.now(UTC) - timedelta(days=91)).isoformat())
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (queue.folder / "notes").mkdir()
    # A link where a folder of a job would be is not followed.
    (queue.folder / str(ids[0]) / "input.txt").unlink(missing_ok=True)
    (queue.folder / str(ids[0])).rmdir()
    _link(queue.folder / str(ids[0]), outside)

    queue.clean_up()

    assert [queue.get(number) is not None for number in (*ids, waiting)] == [False, False, True, True, True]
    assert (outside / "keep.txt").read_text() == "keep"
    assert sorted(path.name for path in queue.folder.iterdir()) == sorted(
        [str(ids[0]), str(ids[3]), str(waiting), "notes"]
    )


def test_ended_jobs_are_filtered_and_paged(queue: JobQueue) -> None:
    ids = [add(queue, "result") for _ in range(5)]
    for number in ids:
        queue.stop(number)
    other = queue.add(UPDATE_PRICES.name, "Update", [], None)
    queue.stop(other)

    page, total = queue.ended(status=None, kind="test", page=2, per_page=2)

    assert total == 5
    assert [j.id for j in page] == [ids[2], ids[1]]
    assert queue.ended(status="failed", kind=None, page=1, per_page=25) == ([], 0)
    assert queue.ended(status="stopped", kind=None, page=1, per_page=25)[1] == 6


def test_the_worker_survives_an_error_and_ends_with_close(
    queue: JobQueue, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("src.dashboard.jobs._TICK_SECONDS", 0.05)
    tick = queue.tick
    calls: list[int] = []

    def failing_once() -> None:
        calls.append(1)
        if len(calls) == 1:
            msg = "broken"
            raise OSError(msg)
        tick()

    monkeypatch.setattr(queue, "tick", failing_once)
    number = add(queue, "result")
    queue.start()
    try:
        deadline = time.monotonic() + 20
        while job(queue, number).status is not JobStatus.FINISHED:
            assert time.monotonic() < deadline
            time.sleep(0.05)
    finally:
        queue.close()

    assert "goes on" in caplog.text


@pytest.mark.parametrize(
    ("stored", "of_job", "expected"),
    [
        ("finished", None, "finished"),
        ("failed", JobStatus.RUNNING, "failed"),
        ("running", JobStatus.RUNNING, "running"),
        ("running", JobStatus.STOPPING, "running"),
        ("running", JobStatus.FAILED, "failed"),
        ("running", JobStatus.STOPPED, "failed"),
        ("running", None, "unknown, started outside the dashboard"),
    ],
)
def test_true_status_of_a_saved_run(stored: str, of_job: JobStatus | None, expected: str) -> None:
    assert backtest_run_status(stored, of_job) == expected


def test_the_table_is_added_to_a_database_that_is_there(database: OwnDatabase) -> None:
    with closing(database._connect()) as connection, connection:
        connection.execute("DROP TABLE jobs")

    again = OwnDatabase(database.path)

    assert make_queue(again).queued() == []


# ── The answers of promote and recheck ───────────────────────────────────


def _answer(status: str, name: str, text: str) -> str:
    return json.dumps({"status": status, "name": name, "text": text})


def _release_job(queue: JobQueue, code: int, *lines: str) -> Job:
    number = queue.add(RELEASE_RECHECK.name, "Recheck releases", ["lines", str(code), *lines], None)
    return until_ended(queue, number)


def test_a_good_answer_is_the_text_of_the_job(queue: JobQueue) -> None:
    done = _release_job(queue, 0, _answer("identical", "dip", "same result"), _answer("identical", "two", "same"))

    assert (done.status, done.progress_text, done.error, done.result) == (
        JobStatus.FINISHED,
        "dip: same result\ntwo: same",
        None,
        None,
    )


def test_a_refusal_is_the_error_of_the_job(queue: JobQueue) -> None:
    log = json.dumps({"timestamp": "t", "level": "ERROR", "domain": "d", "message": "m"})
    done = _release_job(
        queue, 1, log, _answer("identical", "dip", "same result"), _answer("different", "two", "differs: a trade")
    )

    assert done.status is JobStatus.FAILED
    assert done.error == "two: differs: a trade"
    assert done.progress_text == "dip: same result"


def test_such_lines_of_other_work_are_a_result_as_before(queue: JobQueue) -> None:
    number = add(queue, "lines", "0", _answer("failed", "x", "y"))

    done = until_ended(queue, number)

    assert (done.status, done.error, done.result) == (JobStatus.FINISHED, None, _answer("failed", "x", "y"))


def test_a_release_that_went_live_is_the_text_of_the_job(queue: JobQueue) -> None:
    number = queue.add(
        RELEASE_GO_LIVE.name, "Promote to live", ["lines", "0", _answer("live", "dip", "may trade")], None
    )
    done = until_ended(queue, number)

    assert (done.status, done.progress_text, done.error, done.result) == (
        JobStatus.FINISHED,
        "dip: may trade",
        None,
        None,
    )
