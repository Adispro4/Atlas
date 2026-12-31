"""Clean-up (6.2e): only what Atlas wrote and what is old, and only what was shown."""

from __future__ import annotations

import os
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from src.core.file_lock import FileLock
from src.dashboard import cleanup
from src.dashboard.actions import ActionRefused
from src.dashboard.jobs import JOB_DAYS_SETTING, JobStatus


if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dashboard.jobs import JobQueue
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


NOW = datetime.now(UTC)


@pytest.fixture
def jobs(app: FastAPI) -> JobQueue:
    queue: JobQueue = app.state.jobs
    return queue


def _file(path: Path, text: str = "1234") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _log(folder: Path, age: int, name: str = "live_paper") -> Path:
    return _file(folder / f"{name}.jsonl.{date.today() - timedelta(days=age)}")


def _backup(folder: Path, age: int, mode: str = "paper") -> Path:
    return _file(folder / f"live_state_{mode}_{NOW - timedelta(days=age):%Y%m%d_%H%M%S}.sqlite")


def _job(jobs: JobQueue, age: int | None, status: JobStatus = JobStatus.FINISHED) -> Path:
    number = jobs.add("update_prices", "Update", [], None)
    finished = None if age is None else (NOW - timedelta(days=age)).isoformat()
    jobs._update(number, status=status, finished_at=finished)
    _file(jobs.job_folder(number) / "output.txt")
    return jobs.job_folder(number)


def _found(settings: Settings, jobs: JobQueue, ages: cleanup.Ages | None = None) -> set[Path]:
    return {item.path for item in cleanup.find_old(settings, jobs, ages or cleanup.Ages())}


def _delete(settings: Settings, jobs: JobQueue, ages: cleanup.Ages | None = None) -> tuple[int, int, list[str]]:
    ages = ages or cleanup.Ages()
    shown = cleanup.fingerprint(cleanup.find_old(settings, jobs, ages))
    return cleanup.delete(settings, jobs, ages, shown)


def test_only_past_logs_older_than_the_age(settings: Settings, jobs: JobQueue, workspace: Path) -> None:
    logs = workspace / "logs"
    old = {_log(logs, 91), _log(logs, 400, "research-2"), _log(logs, 91, "dashboard")}
    kept = [
        _log(logs, 90),
        _log(logs, 0),
        _file(logs / "live_paper.jsonl"),
        _file(logs / "research-3.jsonl"),
        _file(logs / "notes.jsonl.2000-01-01"),
        _file(logs / "live_paper.jsonl.2000-01-01.bak"),
        _file(logs / "incidents" / "live_paper.jsonl.2000-01-01"),
    ]
    for path in kept:
        os.utime(path, (0, 0))

    assert _found(settings, jobs) == old
    count, size, failed = _delete(settings, jobs)

    assert (count, size, failed) == (3, 12, [])
    assert all(path.exists() for path in kept)
    assert not any(path.exists() for path in old)


def test_today_is_never_old(settings: Settings, jobs: JobQueue, workspace: Path) -> None:
    _log(workspace / "logs", 0)
    yesterday = _log(workspace / "logs", 2)

    assert _found(settings, jobs, cleanup.Ages(logs=1)) == {yesterday}


def test_newest_five_backups_of_each_account_always_stay(settings: Settings, jobs: JobQueue, workspace: Path) -> None:
    folder = workspace / "data" / "backups"
    paper = [_backup(folder, age) for age in (31, 40, 50, 60, 70, 80, 90)]
    live = [_backup(workspace / "data" / "live" / "backups", age, "live") for age in (100, 101, 102, 103, 104)]
    others = [
        _backup(folder, 500, "live"),  # not of the account whose folder this is
        _file(folder / "live_state_paper_20000101_000000.sqlite-wal"),
        _file(folder / "live_state_paper_20001399_000000.sqlite"),
        _file(folder / "my_live_state_paper_20000101_000000.sqlite"),
        _file(workspace / "data" / "live_state_paper_20000101_000000.sqlite"),
    ]

    assert _found(settings, jobs) == {paper[5], paper[6]}
    _delete(settings, jobs)

    assert all(path.exists() for path in (*paper[:5], *live, *others))
    assert not paper[5].exists()


def test_a_young_backup_beyond_the_newest_five_stays(settings: Settings, jobs: JobQueue, workspace: Path) -> None:
    for age in range(1, 9):
        _backup(workspace / "data" / "backups", age)

    assert _found(settings, jobs) == set()


def test_only_old_folders_of_ended_jobs(settings: Settings, jobs: JobQueue) -> None:
    ages = cleanup.Ages(jobs=10)
    old = _job(jobs, 11)
    young = _job(jobs, 9)
    queued = _job(jobs, None, JobStatus.QUEUED)
    running = _job(jobs, 500, JobStatus.RUNNING)
    stopping = _job(jobs, 500, JobStatus.STOPPING)
    held = _job(jobs, 500)
    orphan = _file(jobs.folder / "999" / "output.txt").parent
    lock = FileLock(held / "lock")
    assert lock.acquire()
    try:
        assert _found(settings, jobs, ages) == {old}
        _delete(settings, jobs, ages)
    finally:
        lock.release()

    assert not old.exists()
    assert all(path.exists() for path in (young, queued, running, stopping, held, orphan))


def _link_folder(link: Path, folder: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(folder), str(link))
    else:
        link.symlink_to(folder, target_is_directory=True)


@pytest.mark.skipif(sys.platform == "win32", reason="a link to a file needs special rights on Windows")
def test_links_are_never_listed_or_followed(settings: Settings, jobs: JobQueue, workspace: Path) -> None:
    outside = workspace / "outside"
    target = _file(outside / "keep.txt")
    logs = workspace / "logs"
    logs.mkdir(exist_ok=True)
    (logs / f"live_paper.jsonl.{date.today() - timedelta(days=200)}").symlink_to(target)
    kept = [_backup(outside / "backups", age) for age in range(100, 110)]
    (workspace / "data").mkdir(exist_ok=True)
    _link_folder(workspace / "data" / "backups", outside / "backups")
    job = _job(jobs, 500)
    _link_folder(job / "inside", outside)
    linked = _job(jobs, 500)
    (linked / "output.txt").unlink()
    linked.rmdir()
    _link_folder(linked, outside)

    assert _found(settings, jobs) == {job}
    _delete(settings, jobs)

    assert target.exists()
    assert all(path.exists() for path in kept)


def test_kill_switch_files_survive_in_every_folder(settings: Settings, jobs: JobQueue, workspace: Path) -> None:
    job = _job(jobs, 500)
    folders = [workspace / "data", workspace / "logs", workspace / "data" / "backups", jobs.folder, job]
    switches = [_file(folder / name) for folder in folders for name in ("KILLSWITCH_PAPER", "KILLSWITCH_LIVE")]
    for path in switches:
        os.utime(path, (0, 0))
    _log(workspace / "logs", 500)

    _delete(settings, jobs, cleanup.Ages(1, 1, 1))
    jobs.clean_up()

    assert all(path.exists() for path in switches)


def test_nothing_goes_if_the_list_changed(settings: Settings, jobs: JobQueue, workspace: Path) -> None:
    first = _log(workspace / "logs", 100)
    ages = cleanup.Ages()
    shown = cleanup.fingerprint(cleanup.find_old(settings, jobs, ages))
    second = _log(workspace / "logs", 101)

    with pytest.raises(ActionRefused, match="changed"):
        cleanup.delete(settings, jobs, ages, shown)
    assert first.exists()
    assert second.exists()

    shown = cleanup.fingerprint(cleanup.find_old(settings, jobs, ages))
    second.write_text("written again")
    with pytest.raises(ActionRefused):
        cleanup.delete(settings, jobs, ages, shown)
    assert first.exists()


def test_a_file_that_cannot_be_deleted_is_reported_and_the_rest_goes(
    settings: Settings, jobs: JobQueue, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = _log(workspace / "logs", 100)
    other = _log(workspace / "logs", 101)
    unlink = Path.unlink

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path == held:
            raise PermissionError(13, "in use")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)

    count, size, failed = _delete(settings, jobs)

    assert (count, size) == (1, 4)
    assert failed == [f"{held.name} could not be deleted (in use)."]
    assert not other.exists()


def test_the_queue_by_itself_keeps_to_a_longer_age_and_never_a_shorter_one(
    dashboard: Dashboard, jobs: JobQueue
) -> None:
    old, young = _job(jobs, 100), _job(jobs, 50)
    dashboard.database.set_setting(JOB_DAYS_SETTING, "200")
    jobs.clean_up()
    assert old.exists()

    dashboard.database.set_setting(JOB_DAYS_SETTING, "10")
    jobs.clean_up()
    assert not old.exists()
    assert young.exists()


def _shown(text: str) -> str:
    found = re.search(r"confirm\?shown=([0-9a-f]+)", text)
    assert found is not None
    return found[1]


def test_page_confirmation_delete_and_record(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    old = _log(workspace / "logs", 100)
    token = {"X-Atlas-Token": dashboard.token}

    page = client.get("/system/clean-up").text
    shown = _shown(page)
    dialog = client.get(f"/system/clean-up/confirm?shown={shown}").text
    unconfirmed = client.post("/system/clean-up/delete", data={"shown": shown}, headers=token).text
    assert old.exists()
    done = client.post("/system/clean-up/delete", data={"shown": shown, "confirmed": "yes"}, headers=token).text

    assert "1 item, 4 B" in page
    assert old.name in page
    assert "1 item, 4 B will be deleted for good" in dialog
    assert "needs to be confirmed" in unconfirmed
    assert "Deleted 1 item, 4 B." in done
    assert not old.exists()
    record = dashboard.database.recent_actions()[0]
    assert (record.action, record.status, record.result) == ("system.clean_up", "done", "Deleted 1 item, 4 B.")
    assert record.details == '{"items": 1, "size": "4 B"}'
    assert "nothing old enough" in client.get("/system/clean-up").text


def test_an_old_page_deletes_nothing(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    first = _log(workspace / "logs", 100)
    shown = _shown(client.get("/system/clean-up").text)
    _log(workspace / "logs", 101)

    dialog = client.get(f"/system/clean-up/confirm?shown={shown}").text
    pressed = client.post(
        "/system/clean-up/delete",
        data={"shown": shown, "confirmed": "yes"},
        headers={"X-Atlas-Token": dashboard.token},
    ).text

    assert "Not possible" in dialog
    assert "nothing was deleted" in pressed
    assert first.exists()


def test_deleting_needs_the_token_of_the_page(client: TestClient, workspace: Path) -> None:
    old = _log(workspace / "logs", 100)

    assert client.post("/system/clean-up/delete", data={"confirmed": "yes"}).status_code == 403
    assert old.exists()


def test_ages_are_saved_all_or_none(client: TestClient, dashboard: Dashboard) -> None:
    token = {"X-Atlas-Token": dashboard.token}
    good = client.post("/system/clean-up/ages", data={"logs": "7", "jobs": "8", "backups": "9"}, headers=token)

    assert good.status_code == 204
    assert cleanup.read_ages(dashboard.database) == cleanup.Ages(7, 8, 9)
    for wrong in ("0", "-1", "3651", "x", "", "1.5", "9" * 5000):
        bad = client.post("/system/clean-up/ages", data={"logs": "1", "jobs": wrong, "backups": "1"}, headers=token)
        assert bad.status_code == 400
    assert cleanup.read_ages(dashboard.database) == cleanup.Ages(7, 8, 9)
