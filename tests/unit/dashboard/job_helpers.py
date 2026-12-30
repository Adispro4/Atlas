"""A queue with the fake script, and what the tests of the jobs share."""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING

from src.core.file_lock import is_locked
from src.dashboard.jobs import JOB_KINDS, Job, JobKind, JobQueue, JobStatus


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.dashboard.own_db import OwnDatabase


FAKE = Path(__file__).with_name("fake_research.py")
KINDS = JOB_KINDS | {"test": JobKind("test", "A test", " ".join)}


def make_queue(database: OwnDatabase, **options: object) -> JobQueue:
    return JobQueue(database, script=FAKE, kinds=KINDS, **options)  # type: ignore[arg-type]


def add(queue: JobQueue, *arguments: str, title: str = "A test", **options: object) -> int:
    return queue.add("test", title, list(arguments), None, **options)  # type: ignore[arg-type]


def job(queue: JobQueue, job_id: int) -> Job:
    found = queue.get(job_id)
    assert found is not None
    return found


def until(queue: JobQueue, condition: Callable[[], object], seconds: float = 30) -> None:
    """Tick until *condition* holds."""
    deadline = time.monotonic() + seconds
    while True:
        queue.tick()
        if condition():
            return
        assert time.monotonic() < deadline, [(j.id, j.status, queue.tail(j.id, 20)) for j in queue.active()]
        time.sleep(0.05)


def until_ended(queue: JobQueue, job_id: int) -> Job:
    until(queue, lambda: job(queue, job_id).status not in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.STOPPING))
    return job(queue, job_id)


def until_said(queue: JobQueue, job_id: int, text: str) -> None:
    until(queue, lambda: any(text in line for line in queue.tail(job_id, 50)))


def end_processes(queue: JobQueue) -> None:
    """Kill whatever still runs in the job folders, and take the exit of the own children."""
    for folder in queue.folder.glob("*") if queue.folder.is_dir() else []:
        if (folder / "pid").is_file() and is_locked(folder / "lock"):
            os.kill(int((folder / "pid").read_text()), getattr(signal, "SIGKILL", signal.SIGTERM))
    for process in queue._processes.values():
        process.kill()
        process.wait(timeout=10)
