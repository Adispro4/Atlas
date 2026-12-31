"""The queue of research work (R7, R8).

A job is ``research.py`` in a process of its own (``job_process.py``). The queue keeps a row of each
in ``dashboard.sqlite`` and a folder in ``jobs/<id>/`` beside it, with the output, the lock that the
process holds while it runs, and how it ended. A running job is only ever judged by that lock and
those files, so a queue of a later dashboard follows it as well as the one that started it.

Only one dashboard runs at a time, so two queues never start the same job.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess  # noqa: TID251 - starts research.py as a process of its own
import sys
import threading
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core.file_lock import is_locked
from src.dashboard.actions import ActionRefused


if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Mapping, Sequence

    from src.dashboard.own_db import OwnDatabase


__all__: list[str] = [
    "DOWNLOAD_PRICES",
    "DOWNLOAD_RATES",
    "ENDED",
    "INPUT_PLACEHOLDER",
    "JOB_DAYS_SETTING",
    "JOB_KINDS",
    "REFERENCE_CHECK",
    "RELEASE_GO_LIVE",
    "RELEASE_PROMOTE",
    "RELEASE_RECHECK",
    "REPLAY",
    "RESEARCH_CYCLE",
    "RESEARCH_STEP",
    "STRATEGY_BACKTEST",
    "UPDATE_PRICES",
    "Job",
    "JobKind",
    "JobQueue",
    "JobStatus",
    "command_of",
    "readable_line",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_ROOT = Path(__file__).resolve().parents[2]
_RESEARCH = _ROOT / "research.py"
_JOB_PROCESS = Path(__file__).resolve().parent / "job_process.py"

INPUT_PLACEHOLDER = "{input}"
"""In an argument, this becomes the path of the input file of the job."""

JOB_DAYS_SETTING = "clean_up.job_days"
"""The setting in ``dashboard.sqlite`` with the age from which folders of ended jobs are old."""

_TICK_SECONDS = 1.0
_CLEAN_UP_EVERY = timedelta(hours=1)
_CHUNK_BYTES = 1 << 20
_TAIL_BYTES = 1 << 18
_LINE_CHARS = 2000
_PROGRESS_CHARS = 500
_ERROR_CHARS = 4000
_RESULT_CHARS = 100_000
_ERROR_LINES = 15
_EVENTS = frozenset({"started", "notice", "progress", "finished", "failed", "stopped"})
"""The ``kind`` of the lines that ``strategy-backtest --json`` writes."""
_ANSWERS = {"promoted": True, "live": True, "identical": True, "failed": False, "different": False}
"""The ``status`` of the lines that ``promote``, ``go-live`` and ``recheck`` write with ``--json``, and whether it is
good news."""
_LOST = "The process ended without a result, for example because the PC restarted or it was closed."


class JobStatus(StrEnum):
    """Where a job is."""

    QUEUED = "queued"
    RUNNING = "running"
    STOPPING = "stopping"
    FINISHED = "finished"
    FAILED = "failed"
    STOPPED = "stopped"


ENDED: tuple[JobStatus, ...] = (JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED)


@dataclass(frozen=True)
class JobKind:
    """A sort of work that can be started. *describe* puts the arguments of one job in words."""

    name: str
    title: str
    describe: Callable[[Sequence[str]], str]


def _describe_update(arguments: Sequence[str]) -> str:
    if any(argument.startswith("--universe") for argument in arguments):
        return "Download new daily bars up to today for the symbols of the universe strategies that trade."
    for argument in arguments:
        if argument.startswith("--symbols="):
            return f"Download new bars up to today for {argument.removeprefix('--symbols=').replace(',', ', ')}."
    return "Download new bars up to today for every stored symbol."


def _option(arguments: Sequence[str], name: str) -> str:
    """The value of ``name=value`` among *arguments*, or nothing."""
    return next((a.removeprefix(f"{name}=") for a in arguments if a.startswith(f"{name}=")), "")


def _day_words(text: str) -> str:
    """``20200105``, as ``research.py`` takes it, or ``2020-01-05`` in words. Anything else as it is."""
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return text
    return f"{day.day} {day:%B %Y}"


def _describe_backtest(arguments: Sequence[str]) -> str:
    """Says what the request file asks for, as long as the folder of the job is kept."""
    plain = "Test strategies on stored daily prices."
    try:
        path = arguments[arguments.index("--request") + 1]
        request = json.loads(Path(path).read_text(encoding="utf-8"))
        names = ", ".join(str(entry["name"]) for entry in request["strategies"])
        start, end = str(request["start"]), request.get("end")
    except (ValueError, IndexError, OSError, KeyError, TypeError, AttributeError):
        return plain
    until = "the newest stored day" if end is None else _day_words(str(end))
    return f"Test {names} on stored daily prices, from {_day_words(start)} to {until}."


def _describe_download(arguments: Sequence[str]) -> str:
    symbols = _option(arguments, "--symbols").replace(",", ", ")
    return f"Download daily prices of {symbols} from IBKR, from {_day_words(_option(arguments, '--start'))} to today."


def _describe_rates(arguments: Sequence[str]) -> str:
    start = _day_words(_option(arguments, "--start"))
    return f"Download daily exchange rates between pounds and dollars from IBKR, from {start} to today."


def _describe_reference_check(arguments: Sequence[str]) -> str:  # noqa: ARG001
    return "Repeat every reference run with today's code and stored prices, and list what differs."


def _describe_promote(arguments: Sequence[str]) -> str:
    return (
        f"Promote {_option(arguments, '--strategy')} to paper trading as {_option(arguments, '--as')}, "
        f"from run {_option(arguments, '--run')}. Its backtest is repeated first."
    )


def _describe_go_live(arguments: Sequence[str]) -> str:
    words = command_of(arguments)
    name = words[1] if len(words) > 1 else "a release"
    return (
        f"Promote release {_option(words, '--release')} of {name} to live, with real money. Its backtest is repeated "
        "first with the settings of the live account. Nothing is started."
    )


def _describe_recheck(arguments: Sequence[str]) -> str:
    words = command_of(arguments)
    names = [word for word in words[1:] if not word.startswith("-")]
    which = ", ".join(names) if names else "every release"
    return f"Repeat the backtest of {which} with today's code and settings."


def _describe_replay(arguments: Sequence[str]) -> str:
    words = command_of(arguments)
    name = words[1] if len(words) > 1 else "a release"
    return f"Run {name} over the days that it traded, to compare that with what happened."


def command_of(arguments: Sequence[str]) -> list[str]:
    """The arguments of ``research.py`` from the command on, without ``--config`` before it."""
    return list(arguments[1:] if arguments[:1] and arguments[0].startswith("--config=") else arguments)


_STEP_WORDS = {
    "search": "Search over ranges",
    "walk-forward": "Walk-forward",
    "check": "Check on unseen data",
    "costs": "Doubled costs",
    "stress": "Stress periods",
    "monte-carlo": "Likely year",
    "correlation": "Likeness to other strategies",
}


def _describe_step(arguments: Sequence[str]) -> str:
    words = command_of(arguments)
    if len(words) < 3 or words[1] not in _STEP_WORDS:  # noqa: PLR2004 - "step", the kind and the name
        return "Run one step of research on a strategy."
    text = f"{_STEP_WORDS[words[1]]} of {words[2]} version {_option(words, '--version')}"
    if start := _option(words, "--start"):
        text += f", from {_day_words(start)}"
    if run := _option(words, "--run"):
        text += f", from the saved run {run}"
    return f"{text}."


def _describe_cycle(arguments: Sequence[str]) -> str:
    words = command_of(arguments)
    if len(words) < 2:  # noqa: PLR2004 - "cycle" and the name
        return "Run every step of research on a strategy."
    until = _option(words, "--until")
    end = f"up to {_STEP_WORDS.get(until, until.capitalize())}" if until else "up to the end"
    return f"Run the steps of {words[1]} version {_option(words, '--version')} one after the other, {end}."


UPDATE_PRICES = JobKind("update_prices", "Update stored prices", _describe_update)
STRATEGY_BACKTEST = JobKind("strategy_backtest", "Backtest", _describe_backtest)
DOWNLOAD_PRICES = JobKind("download_prices", "Download prices", _describe_download)
DOWNLOAD_RATES = JobKind("download_rates", "Download exchange rates", _describe_rates)
REFERENCE_CHECK = JobKind("reference_check", "Check reference runs", _describe_reference_check)

RESEARCH_STEP = JobKind("research_step", "Research step", _describe_step)
RESEARCH_CYCLE = JobKind("research_cycle", "Full cycle", _describe_cycle)

RELEASE_PROMOTE = JobKind("release_promote", "Promote to paper", _describe_promote)
RELEASE_GO_LIVE = JobKind("release_go_live", "Promote to live", _describe_go_live)
RELEASE_RECHECK = JobKind("release_recheck", "Recheck releases", _describe_recheck)
REPLAY = JobKind("replay_release", "Compare with backtest", _describe_replay)
_RELEASE_KINDS = frozenset({RELEASE_PROMOTE.name, RELEASE_GO_LIVE.name, RELEASE_RECHECK.name})

JOB_KINDS: dict[str, JobKind] = {
    kind.name: kind
    for kind in (
        UPDATE_PRICES,
        STRATEGY_BACKTEST,
        DOWNLOAD_PRICES,
        DOWNLOAD_RATES,
        REFERENCE_CHECK,
        RESEARCH_STEP,
        RESEARCH_CYCLE,
        RELEASE_PROMOTE,
        RELEASE_GO_LIVE,
        RELEASE_RECHECK,
        REPLAY,
    )
}


@dataclass(frozen=True)
class Job:
    """A row of the table of jobs."""

    id: int
    created_at: str
    kind: str
    title: str
    arguments: tuple[str, ...]
    status: JobStatus
    started_at: str | None
    finished_at: str | None
    exit_code: int | None
    run_id: str | None
    share: float | None
    progress_text: str | None
    result: str | None
    error: str | None
    action_id: int | None
    queue_order: int


_COLUMNS = (
    "id, created_at, kind, title, arguments, status, started_at, finished_at, exit_code, run_id, share, "
    "progress_text, result, error, action_id, queue_order"
)


@dataclass
class _Follow:
    """How far the output of a running job is read."""

    releases: bool = False
    """Whether its answers are lines about releases."""
    answers: list[tuple[bool, str]] = field(default_factory=list)
    offset: int = 0
    last_event: str | None = None
    updates: dict[str, object] = field(default_factory=dict)


class JobQueue:
    """Starts, follows and stops jobs. ``tick`` does one round, and ``start`` does it every second."""

    def __init__(
        self,
        database: OwnDatabase,
        *,
        limit: int = 1,
        script: Path = _RESEARCH,
        kinds: Mapping[str, JobKind] = JOB_KINDS,
        grace_seconds: float = 30.0,
        kill_after_seconds: float = 60.0,
        keep_jobs: int = 500,
        keep_days: int = 90,
    ) -> None:
        self.database = database
        self.kinds = kinds
        self.folder = database.path.parent / "jobs"
        self._limit = limit
        self._script = script
        self._grace = timedelta(seconds=grace_seconds)
        self._kill_after = timedelta(seconds=kill_after_seconds)
        self._keep_jobs = keep_jobs
        self._keep_days = timedelta(days=keep_days)
        self._lock = threading.RLock()
        self._processes: dict[int, subprocess.Popen[bytes]] = {}
        self._follows: dict[int, _Follow] = {}
        self._next_clean_up = datetime.now(UTC)
        self._wake = threading.Event()
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None

    # ── The worker ───────────────────────────────────────────────────────

    def start(self) -> None:
        """Look after the jobs in a thread of its own until ``close``."""
        self._quit.clear()
        self._thread = threading.Thread(target=self._work, name="jobs", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """End the thread. Running jobs go on."""
        self._quit.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _work(self) -> None:
        while not self._quit.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("The queue of jobs failed, and goes on", extra=_DOMAIN)
            self._wake.wait(_TICK_SECONDS)
            self._wake.clear()

    def tick(self) -> None:
        """Read the output of running jobs, note the ends, and start what may start."""
        with self._lock:
            for job in self.active():
                self._follow(job)
            free = self._limit - len(self.active())
            for job in self.queued()[: max(free, 0)]:
                self._launch(job)
            if datetime.now(UTC) >= self._next_clean_up:
                self._next_clean_up = datetime.now(UTC) + _CLEAN_UP_EVERY
                self.clean_up()

    # ── What a page asks for ─────────────────────────────────────────────

    def add(
        self,
        kind: str,
        title: str,
        arguments: Sequence[str],
        action_id: int | None,
        *,
        input_text: str | None = None,
    ) -> int:
        """Put a job at the end of the queue and return its number.

        *arguments* are those of ``research.py``, one string each. A value that came from a
        page belongs behind its option, as in ``--symbols=KO``, so that it is never an option.
        """
        if kind not in self.kinds:
            msg = f"There is no work of the kind '{kind}'."
            raise ActionRefused(msg)
        if any(not isinstance(a, str) or any(c in a for c in "\0\r\n") for a in arguments):
            msg = "An argument must be text in one line."
            raise ActionRefused(msg)
        wants_input = any(INPUT_PLACEHOLDER in argument for argument in arguments)
        if wants_input != (input_text is not None):
            msg = "An input file and the place for it belong together."
            raise ValueError(msg)
        with self._lock, self.database.connect() as connection:
            order = connection.execute("SELECT COALESCE(MAX(queue_order), 0) + 1 FROM jobs").fetchone()[0]
            cursor = connection.execute(
                "INSERT INTO jobs (created_at, kind, title, arguments, status, action_id, queue_order) "
                "VALUES (?, ?, ?, '[]', ?, ?, ?)",
                (_now(), kind, title, JobStatus.QUEUED, action_id, order),
            )
            job_id = cursor.lastrowid
            if job_id is None:
                msg = "The job was not recorded"
                raise RuntimeError(msg)
            # In the same transaction, so that a job whose folder cannot be made is not queued.
            folder = self._new_folder(job_id)
            final = list(arguments)
            if input_text is not None:
                input_file = folder / "input.txt"
                input_file.write_text(input_text, encoding="utf-8")
                final = [argument.replace(INPUT_PLACEHOLDER, str(input_file)) for argument in final]
            connection.execute("UPDATE jobs SET arguments = ? WHERE id = ?", (json.dumps(final), job_id))
        self._wake.set()
        return job_id

    def stop(self, job_id: int) -> str:
        """Take a queued job out, or ask a running one to stop."""
        with self._lock:
            job = self._known(job_id)
            if job.status is JobStatus.QUEUED:
                self._update(job_id, status=JobStatus.STOPPED, finished_at=_now())
                return "It was taken out of the queue."
            if job.status is JobStatus.RUNNING:
                (self.job_folder(job_id) / "stop").write_text(_now(), encoding="utf-8")
                self._update(job_id, status=JobStatus.STOPPING)
                return "It was asked to stop."
        msg = "It is already stopping." if job.status is JobStatus.STOPPING else "It has already ended."
        raise ActionRefused(msg)

    def can_kill(self, job: Job) -> bool:
        """Whether a stop was asked for so long ago that the process may be ended by force."""
        if job.status is not JobStatus.STOPPING:
            return False
        try:
            asked = (self.job_folder(job.id) / "stop").stat().st_mtime
        except OSError:
            return False
        return datetime.now(UTC) - datetime.fromtimestamp(asked, UTC) >= self._kill_after

    def kill(self, job_id: int) -> str:
        """End the process of a job that did not stop."""
        with self._lock:
            job = self._known(job_id)
            if not self.can_kill(job):
                msg = "A run can be ended by force only after it was asked to stop and did not."
                raise ActionRefused(msg)
            folder = self.job_folder(job_id)
            pid = _read_pid(folder)
            process = self._processes.get(job_id)
            # The lock says that the process of the pid file is still the job, not another with its number.
            if not is_locked(folder / "lock"):
                msg = "It has already ended."
                raise ActionRefused(msg)
            try:
                if pid is not None:
                    os.kill(pid, signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)
                elif process is not None:
                    process.kill()
                else:
                    msg = "Its process is not known."
                    raise ActionRefused(msg)
            except OSError as exc:
                msg = f"The process could not be ended: {exc}"
                raise ActionRefused(msg) from exc
        self._wake.set()
        return "Its process was ended."

    def to_front(self, job_id: int) -> str:
        """Make a queued job the next one to start."""
        with self._lock:
            job = self._known(job_id)
            if job.status is not JobStatus.QUEUED:
                msg = "Only a waiting run can be moved."
                raise ActionRefused(msg)
            first = self.queued()[0]
            if first.id != job_id:
                self._update(job_id, queue_order=first.queue_order - 1)
        return "It is next."

    # ── What a page reads ────────────────────────────────────────────────

    def get(self, job_id: int) -> Job | None:
        """The job with this number, or ``None``."""
        if not 0 < job_id < 2**62:
            return None
        found = self._select("WHERE id = ?", (job_id,))
        return found[0] if found else None

    def active(self) -> list[Job]:
        """Jobs that run, also those that are stopping."""
        return self._select("WHERE status IN (?, ?) ORDER BY started_at, id", (JobStatus.RUNNING, JobStatus.STOPPING))

    def queued(self) -> list[Job]:
        """Waiting jobs, the next one first."""
        return self._select("WHERE status = ? ORDER BY queue_order, id", (JobStatus.QUEUED,))

    def ended(self, *, status: str | None, kind: str | None, page: int, per_page: int) -> tuple[list[Job], int]:
        """One page of the ended jobs, newest first, and how many there are with these filters."""
        wanted = [JobStatus(status)] if status in ENDED else list(ENDED)
        where = f"status IN ({', '.join('?' * len(wanted))})"
        values: list[object] = [*wanted]
        if kind is not None:
            where += " AND kind = ?"
            values.append(kind)
        with self.database.connect() as connection:
            total = connection.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}", values).fetchone()[0]  # noqa: S608
        rows = self._select(
            f"WHERE {where} ORDER BY finished_at DESC, id DESC LIMIT ? OFFSET ?",
            (*values, per_page, (max(page, 1) - 1) * per_page),
        )
        return rows, total

    def status_of_run(self, run_id: str) -> JobStatus | None:
        """The status of the newest job that made the saved run *run_id*, or ``None``."""
        found = self._select("WHERE run_id = ? ORDER BY id DESC LIMIT 1", (run_id,))
        return found[0].status if found else None

    def job_folder(self, job_id: int) -> Path:
        return self.folder / str(job_id)

    def output_file(self, job_id: int) -> Path:
        return self.job_folder(job_id) / "output.txt"

    def tail(self, job_id: int, lines: int) -> list[str]:
        """The last lines of the output, long ones cut short. Empty if there is none."""
        try:
            with self.output_file(job_id).open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(size - _TAIL_BYTES, 0))
                text = stream.read(_TAIL_BYTES).decode("utf-8", errors="replace")
        except FileNotFoundError:
            return []
        found = text.splitlines()
        if size > _TAIL_BYTES:
            found = found[1:]  # the first one is cut in two
        return [line[:_LINE_CHARS] for line in found[-lines:]]

    # ── Starting and following ───────────────────────────────────────────

    def _launch(self, job: Job) -> None:
        folder = self.job_folder(job.id)
        # Running before the process exists: a crash in between must not start it a second time.
        self._update(job.id, status=JobStatus.RUNNING, started_at=_now())
        command = [sys.executable, str(_JOB_PROCESS), str(folder), str(self._script), "--", *job.arguments]
        environment = {
            **os.environ,
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            # research.py then also writes its log to the output, which would otherwise say little.
            "DEV_MODE": "true",
        }
        options: dict[str, Any] = {"start_new_session": True}
        if sys.platform == "win32":
            options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        try:
            with (folder / "output.txt").open("ab") as output:
                self._processes[job.id] = subprocess.Popen(  # noqa: S603 - a list, and no shell
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    env=environment,
                    **options,
                )
        except OSError as exc:
            logger.exception("Job %d could not be started", job.id, extra=_DOMAIN)
            self._update(job.id, status=JobStatus.FAILED, finished_at=_now(), error=f"It could not be started: {exc}")

    def _follow(self, job: Job) -> None:
        folder = self.job_folder(job.id)
        process = self._processes.get(job.id)
        if process is not None:
            process.poll()  # takes the exit status, so that no zombie is left
        # In this order: the pid file is written after the lock is taken, and exit.json before it is given back.
        began = (folder / "pid").exists()
        held = is_locked(folder / "lock")
        end = _read_exit(folder)
        starting = (
            not began
            and (process is None or process.returncode is None)
            and job.started_at is not None
            and datetime.now(UTC) - datetime.fromisoformat(job.started_at) < self._grace
        )
        ended = end is not None or not (held or starting)
        if ended and process is not None and process.returncode is None and end is None:
            process.kill()  # it never took the lock

        follow = self._follows.setdefault(job.id, _Follow(releases=job.kind in _RELEASE_KINDS))
        self._read_output(job.id, follow, final=ended)
        updates = dict(follow.updates)
        follow.updates.clear()
        if ended:
            updates.update(self._ending(job, follow, end, updates.get("error")))
            del self._follows[job.id]
        if updates:
            self._update(job.id, **updates)

    def _ending(self, job: Job, follow: _Follow, end: int | None, said: object) -> dict[str, object]:
        """The columns of a job whose process is gone.

        *end* is its exit code, if it wrote one. *said* is the reason from the output
        that was read in this round, which is not in the database yet.
        """
        stop_asked = job.status is JobStatus.STOPPING or (self.job_folder(job.id) / "stop").exists()
        if end == 0:
            status = JobStatus.STOPPED if follow.last_event == "stopped" else JobStatus.FINISHED
        elif stop_asked or follow.last_event == "stopped":
            status = JobStatus.STOPPED
        else:
            status = JobStatus.FAILED
        values: dict[str, object] = {"status": status, "finished_at": _now(), "exit_code": end}
        if status is JobStatus.FAILED:
            stored = self.get(job.id)
            error = said if isinstance(said, str) else stored.error if stored is not None else None
            last = "\n".join(readable_line(line) for line in self.tail(job.id, _ERROR_LINES))
            if end is None:
                error = f"{_LOST}\n{last}".strip()
            values["error"] = (error or last or f"It ended with exit code {end}.")[-_ERROR_CHARS:]
        return values

    def _read_output(self, job_id: int, follow: _Follow, *, final: bool) -> None:
        """Take in the whole lines that are new. At the end, also a last line without its newline."""
        try:
            with self.output_file(job_id).open("rb") as stream:
                while True:
                    stream.seek(follow.offset)
                    chunk = stream.read(_CHUNK_BYTES)
                    complete, newline, rest = chunk.rpartition(b"\n")
                    if newline:
                        follow.offset += len(complete) + 1
                        for line in complete.split(b"\n"):
                            _take_line(follow, line)
                    elif len(chunk) == _CHUNK_BYTES:
                        follow.offset += len(chunk)  # a line that is too long to be a result
                    if len(chunk) < _CHUNK_BYTES:
                        break
                if final and rest:
                    _take_line(follow, rest)
                    follow.offset += len(rest)
        except FileNotFoundError:
            return

    # ── Old jobs ─────────────────────────────────────────────────────────

    def clean_up(self) -> None:
        """Drop the oldest ended jobs beyond the number that is kept, and folders of old ones."""
        with self._lock:
            ended = f"status IN ({', '.join('?' * len(ENDED))})"
            beyond = self._select(f"WHERE {ended} ORDER BY id DESC LIMIT -1 OFFSET ?", (*ENDED, self._keep_jobs))
            for job in beyond:
                self._delete_folder(job.id)
                with self.database.connect() as connection:
                    connection.execute("DELETE FROM jobs WHERE id = ?", (job.id,))
                self._processes.pop(job.id, None)
            # By itself it never removes anything earlier than the built-in age, only later if that is set.
            kept = max(self._keep_days, timedelta(days=self._set_days() or 0))
            for job, _folder in self.old_folders(datetime.now(UTC) - kept):
                self._delete_folder(job.id)

    def old_folders(self, before: datetime) -> list[tuple[Job, Path]]:
        """Jobs that ended before *before* and whose folder may be removed, with that folder."""
        if _is_link(self.folder):
            return []
        ended = f"status IN ({', '.join('?' * len(ENDED))})"
        found = []
        for job in self._select(f"WHERE {ended} AND finished_at < ? ORDER BY id", (*ENDED, before.isoformat())):
            folder = self.job_folder(job.id)
            if folder.is_dir() and not _is_link(folder) and not is_locked(folder / "lock") and not _halts(folder):
                found.append((job, folder))
        return found

    def delete_old_folder(self, job_id: int, before: datetime) -> bool:
        """Remove the folder of a job if it is still old. Whether it is gone."""
        with self._lock:
            if job_id not in {job.id for job, _folder in self.old_folders(before)}:
                return False
            self._delete_folder(job_id)
            return not self.job_folder(job_id).exists()

    def _set_days(self) -> int | None:
        text = self.database.get_setting(JOB_DAYS_SETTING)
        return int(text) if text is not None and text.isdecimal() and len(text) <= 4 else None  # noqa: PLR2004

    def _delete_folder(self, job_id: int) -> None:
        """Remove ``jobs/<id>``, and nothing else."""
        folder = self.folder / str(int(job_id))
        if folder.is_dir() and not _is_link(folder) and not _is_link(self.folder) and not _halts(folder):
            shutil.rmtree(folder, ignore_errors=True)

    def _new_folder(self, job_id: int) -> Path:
        """An empty folder. Files of an earlier database with the same number are removed."""
        folder = self.job_folder(job_id)
        if is_locked(folder / "lock"):
            msg = f"A job of an earlier database still runs in {folder}. Try again when it has ended."
            raise ActionRefused(msg)
        self._delete_folder(job_id)
        folder.mkdir(parents=True)
        return folder

    # ── The table ────────────────────────────────────────────────────────

    def _known(self, job_id: int) -> Job:
        job = self.get(job_id)
        if job is None:
            msg = "There is no such run."
            raise ActionRefused(msg)
        return job

    def _select(self, tail: str, values: Sequence[object]) -> list[Job]:
        with self.database.connect() as connection:
            rows = connection.execute(f"SELECT {_COLUMNS} FROM jobs {tail}", tuple(values)).fetchall()  # noqa: S608
        return [_job(row) for row in rows]

    def _update(self, job_id: int, **values: object) -> None:
        columns = ", ".join(f"{name} = ?" for name in values)
        with self.database.connect() as connection:
            connection.execute(f"UPDATE jobs SET {columns} WHERE id = ?", (*values.values(), job_id))  # noqa: S608


def _is_link(path: Path) -> bool:
    """A symbolic link, or on Windows a junction."""
    return path.is_symlink() or path.is_junction()


def _halts(folder: Path) -> bool:
    """Whether a kill switch file is anywhere in *folder*. Such a folder is never removed."""
    return any(
        name.upper().startswith("KILLSWITCH") for _, folders, files in os.walk(folder) for name in (*folders, *files)
    )


def _job(row: sqlite3.Row | tuple[Any, ...]) -> Job:
    values = list(row)
    values[4] = tuple(json.loads(values[4]))
    values[5] = JobStatus(values[5])
    return Job(*values)


def _take_line(follow: _Follow, raw: bytes) -> None:
    """Note what a line of output says, if it is one of the JSON lines of research.py."""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text.startswith("{"):
        return
    values = _object(text)
    if values is None:
        return
    if follow.releases and _take_answer(follow, values):
        return
    kind = values.get("kind")
    if isinstance(kind, str) and kind in _EVENTS:
        follow.last_event = kind
        run_id, message, share = values.get("run_id"), values.get("text"), values.get("share")
        if isinstance(run_id, str) and run_id:
            follow.updates["run_id"] = run_id[:100]
        if isinstance(share, int | float) and not isinstance(share, bool) and 0 <= share <= 1:
            follow.updates["share"] = float(share)
        if isinstance(message, str):
            follow.updates["error" if kind == "failed" else "progress_text"] = message[:_PROGRESS_CHARS]
    elif "kind" not in values and not _is_log_line(values) and len(text) <= _RESULT_CHARS:
        follow.updates["result"] = text


def _take_answer(follow: _Follow, values: Mapping[str, object]) -> bool:
    """Note a line about a release: what is good as the text of the job, a refusal as its error."""
    status, name, text = values.get("status"), values.get("name"), values.get("text")
    if not (isinstance(status, str) and status in _ANSWERS and isinstance(name, str) and isinstance(text, str)):
        return False
    follow.answers.append((_ANSWERS[status], f"{name}: {text}"))
    for column, good in (("progress_text", True), ("error", False)):
        if said := [line for was_good, line in follow.answers if was_good is good]:
            follow.updates[column] = "\n".join(said)[:_ERROR_CHARS]
    return True


def _object(text: str) -> dict[str, object] | None:
    try:
        values = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return values if isinstance(values, dict) else None


def _is_log_line(values: Mapping[str, object]) -> bool:
    return {"timestamp", "level", "domain", "message"} <= values.keys()


def readable_line(line: str) -> str:
    """A line of the log as ``LEVEL message``, any other line as it is."""
    values = _object(line) if line.startswith("{") else None
    if values is None or not _is_log_line(values):
        return line
    text = f"{values['level']} {values['message']}"
    exception = values.get("exception")
    return f"{text}\n{exception}" if isinstance(exception, str) else text


def _read_pid(folder: Path) -> int | None:
    try:
        pid = int((folder / "pid").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return pid if pid > 1 else None


def _read_exit(folder: Path) -> int | None:
    try:
        code = json.loads((folder / "exit.json").read_text(encoding="utf-8"))["code"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return code if isinstance(code, int) else None


def _now() -> str:
    return datetime.now(UTC).isoformat()
