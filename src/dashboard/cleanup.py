"""What is old enough to delete, and deleting it (6.2e).

Three groups and nothing else: past log files, folders of ended jobs, and backups of the state
databases. Only regular files directly in their folder whose whole name is one that Atlas writes,
never through a link. The list is made again before anything is deleted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from src.dashboard.actions import ActionRefused
from src.dashboard.jobs import JOB_DAYS_SETTING
from src.dashboard.log_lines import find_log_files


if TYPE_CHECKING:
    from src.dashboard.jobs import JobQueue
    from src.dashboard.own_db import OwnDatabase
    from src.dashboard.settings import Settings


__all__: list[str] = [
    "Ages",
    "Group",
    "OldItem",
    "delete",
    "failures_in_words",
    "find_old",
    "fingerprint",
    "log_folders",
    "read_ages",
    "save_ages",
]

_BACKUPS_KEPT = 5
_MOST_DAYS = 3650
_LOG_DAYS_SETTING = "clean_up.log_days"
_BACKUP_DAYS_SETTING = "clean_up.backup_days"
_NAMED_FAILURES = 5


class Group(StrEnum):
    """What can be deleted."""

    LOGS = "Past log files"
    JOBS = "Folders of ended runs"
    BACKUPS = "Backups of the state databases"


@dataclass(frozen=True)
class Ages:
    """From how many days on something is old."""

    logs: int = 90
    jobs: int = 90
    backups: int = 30


@dataclass(frozen=True)
class OldItem:
    """A file, or the folder of a job, that is old enough to delete."""

    group: Group
    path: Path
    size: int
    changed: int
    """Time of the last change, in nanoseconds."""
    job_id: int | None = None


def read_ages(database: OwnDatabase) -> Ages:
    """The ages that are set. A value that makes no sense counts as not set."""

    def days(key: str, default: int) -> int:
        text = database.get_setting(key)
        if text is None or not text.isdecimal() or not 1 <= int(text) <= _MOST_DAYS:
            return default
        return int(text)

    standard = Ages()
    return Ages(
        days(_LOG_DAYS_SETTING, standard.logs),
        days(JOB_DAYS_SETTING, standard.jobs),
        days(_BACKUP_DAYS_SETTING, standard.backups),
    )


def save_ages(database: OwnDatabase, logs: str, jobs: str, backups: str) -> str:
    """Store the ages, all three or none."""
    texts = (logs.strip(), jobs.strip(), backups.strip())
    if not all(t.isascii() and t.isdecimal() and len(t) <= 4 and 1 <= int(t) <= _MOST_DAYS for t in texts):  # noqa: PLR2004
        msg = f"Each age is a whole number of days from 1 to {_MOST_DAYS}."
        raise ActionRefused(msg)
    for key, text in zip((_LOG_DAYS_SETTING, JOB_DAYS_SETTING, _BACKUP_DAYS_SETTING), texts, strict=True):
        database.set_setting(key, str(int(text)))
    return "The ages were changed."


def log_folders(settings: Settings) -> list[Path]:
    """The folders that ``research.py``, ``dashboard.py`` and ``live.py`` write logs into."""
    folders = [Path(settings.research.storage.log_dir).resolve()]
    folders.extend(account.log_dir for account in settings.accounts)
    return list(dict.fromkeys(folders))


def find_old(settings: Settings, jobs: JobQueue, ages: Ages, now: datetime | None = None) -> list[OldItem]:
    """Everything that is old enough, in a fixed order."""
    now = now or datetime.now(UTC)
    items = [*_old_logs(settings, ages.logs, now), *_old_jobs(jobs, ages.jobs, now)]
    items.extend(_old_backups(settings, ages.backups, now))
    return sorted(items, key=lambda item: (item.group.value, str(item.path)))


def fingerprint(items: list[OldItem]) -> str:
    """Changes if anything in the list is added, gone or different."""
    facts = [[item.group.value, str(item.path), item.size, item.changed] for item in items]
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()


def delete(settings: Settings, jobs: JobQueue, ages: Ages, shown: str) -> tuple[int, int, list[str]]:
    """Delete what is old now, if it is what the page showed.

    Returns how many went, their size, and a sentence for each that could not be deleted.
    Raises ``ActionRefused`` if the list is no longer the one that was *shown*.
    """
    now = datetime.now(UTC)
    items = find_old(settings, jobs, ages, now)
    if fingerprint(items) != shown:
        msg = "The list has changed since the page showed it, so nothing was deleted. Look at it again."
        raise ActionRefused(msg)
    count, size = 0, 0
    failed: list[str] = []
    for item in items:
        try:
            if item.job_id is not None:
                if not jobs.delete_old_folder(item.job_id, now - timedelta(days=ages.jobs)):
                    failed.append(f"The folder of run {item.job_id} could not be deleted completely.")
                    continue
            else:
                if not stat.S_ISREG(os.lstat(item.path).st_mode):
                    failed.append(f"{item.path.name} is no longer an ordinary file.")
                    continue
                item.path.unlink()
        except OSError as exc:
            # Windows refuses to delete a file that is open.
            failed.append(f"{item.path.name} could not be deleted ({exc.strerror or type(exc).__name__}).")
            continue
        count += 1
        size += item.size
    return count, size, failed


def failures_in_words(failed: list[str]) -> str:
    """The first few failures, and how many more there are."""
    words = " ".join(failed[:_NAMED_FAILURES])
    if len(failed) > _NAMED_FAILURES:
        words += f" And {len(failed) - _NAMED_FAILURES} more."
    return words


def _file(group: Group, path: Path) -> OldItem | None:
    try:
        facts = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(facts.st_mode):
        return None
    return OldItem(group, path, facts.st_size, facts.st_mtime_ns)


def _old_logs(settings: Settings, days: int, now: datetime) -> list[OldItem]:
    # The name of a log has the day on the clock of this computer. Today's is never old, as days is at least 1.
    oldest = now.astimezone().date() - timedelta(days=max(days, 1))
    past = (
        log.path
        for folder in log_folders(settings)
        for log in find_log_files(folder)
        if log.day is not None and log.day < oldest
    )
    return [item for path in past if (item := _file(Group.LOGS, path)) is not None]


def _old_jobs(jobs: JobQueue, days: int, now: datetime) -> list[OldItem]:
    found = []
    for job, folder in jobs.old_folders(now - timedelta(days=days)):
        size, changed = 0, 0
        for root, _, files in os.walk(folder):
            for name in files:
                try:
                    facts = os.lstat(Path(root) / name)
                except OSError:
                    continue
                size += facts.st_size
                changed = max(changed, facts.st_mtime_ns)
        found.append(OldItem(Group.JOBS, folder, size, changed, job.id))
    return found


def _old_backups(settings: Settings, days: int, now: datetime) -> list[OldItem]:
    """``live_state_{mode}_{YYYYMMDD_HHMMSS}.sqlite`` in ``backups`` beside the state database."""
    oldest = now - timedelta(days=days)
    databases = {path for account in settings.accounts for path in (account.state_db, account.audit_db)}
    found: list[OldItem] = []
    for account in settings.accounts:
        folder = account.state_db.parent / "backups"
        if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
            continue
        name = re.compile(rf"live_state_{re.escape(account.mode)}_(\d{{8}}_\d{{6}})\.sqlite")
        stamped: dict[datetime, OldItem] = {}
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            match = name.fullmatch(path.name)
            if match is None or path in databases:
                continue
            try:
                made = datetime.strptime(match[1], "%Y%m%d_%H%M%S").replace(tzinfo=UTC)
            except ValueError:
                continue
            if (item := _file(Group.BACKUPS, path)) is not None:
                stamped[made] = item
        # The newest ones stay, however old they are.
        found.extend(stamped[made] for made in sorted(stamped, reverse=True)[_BACKUPS_KEPT:] if made < oldest)
    return found
