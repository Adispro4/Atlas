"""What the pages of the incident reports show, and the text file for an investigation (R53, R54)."""

from __future__ import annotations

import logging
import platform
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from src.core.errors import ConfigurationError
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard.backtest_shared import day_words
from src.dashboard.comparer import release_names
from src.dashboard.incidents import scrub
from src.dashboard.own_db import StoredReport
from src.dashboard.settings import check_account


if TYPE_CHECKING:
    from src.dashboard.own_db import OwnDatabase, StoredIncident
    from src.dashboard.settings import Account


__all__: list[str] = [
    "STATUS_WORDS",
    "DayLine",
    "IncidentList",
    "incident_list",
    "open_words",
    "report_of",
    "report_text",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_ROOT = Path(__file__).resolve().parents[2]
_WINDOWS_PATH = re.compile(r"""(?:[A-Za-z]:|\\\\[^\\/\s"']+)[\\/](?:[^\\/\n:*?"<>|']+[\\/])*""")
_UNIX_PATH = re.compile(r"""(?<![\w.:/-])/(?:[^/\s"':]+/)+""")
STATUS_WORDS = {"open": "Open", "solved": "Solved", "closed": "Closed by itself"}
_NO_REPORT = "Atlas made no report of this day. It found these differences later, in a comparison with the backtest."


@dataclass(frozen=True)
class DayLine:
    """One day in the list. A day without findings says so (R54)."""

    day: str
    words: str
    result: str
    notes: list[str]
    open: int


@dataclass(frozen=True)
class IncidentList:
    open: list[tuple[StoredIncident, str]]
    """Each with its day in words."""
    days: list[DayLine]


def count_words(number: int, one: str, many: str | None = None) -> str:
    return f"{number} {one if number == 1 else many or one + 's'}"


def _result(found: list[StoredIncident]) -> str:
    if not found:
        return "No findings"
    still = sum(item.status == "open" for item in found)
    return f"{count_words(len(found), 'finding')}, {still} open"


def report_of(database: OwnDatabase, mode: str, day: str) -> StoredReport | None:
    """The report of *day*. A day can have findings without one, and then this says so. ``None``: it has neither."""
    stored = database.report(mode, day)
    if stored is not None:
        return stored
    found = database.incidents(mode, day=day)
    if not found:
        return None
    return StoredReport(mode, day, max(item.first_seen for item in found), [_NO_REPORT], complete=True)


def incident_list(database: OwnDatabase, account: Account) -> IncidentList:
    found = database.incidents(account.mode)
    reports = database.reports(account.mode)
    listed = {report.day for report in reports}
    without = [
        report
        for day in {item.day for item in found} - listed
        if (report := report_of(database, account.mode, day)) is not None and report.notes == [_NO_REPORT]
    ]
    days = [
        DayLine(
            report.day,
            day_words(date.fromisoformat(report.day)),
            _result(mine := [item for item in found if item.day == report.day]),
            report.notes,
            sum(item.status == "open" for item in mine),
        )
        for report in sorted([*reports, *without], key=lambda report: report.day, reverse=True)
    ]
    still = [(item, day_words(date.fromisoformat(item.day))) for item in found if item.status == "open"]
    return IncidentList(still, days)


def open_words(database: OwnDatabase, mode: str) -> str | None:
    """The line of the Overview card, ``None`` if nothing is open."""
    try:
        found = database.incidents(mode, open_only=True)
    except sqlite3.Error as exc:
        logger.warning("The incidents cannot be read: %s", exc, extra=_DOMAIN)
        return "The incidents cannot be read."
    if not found:
        return None
    serious = sum(item.serious for item in found)
    words = count_words(len(found), "open incident")
    return f"{words}, {serious} serious" if serious else words


def without_paths(text: str) -> str:
    """*text* with paths inside the project made short, and of other paths only the name of the file."""
    for root in (str(_ROOT), _ROOT.as_posix(), str(_ROOT).replace("\\", "\\\\")):
        text = text.replace(f"{root}\\\\", "").replace(f"{root}\\", "").replace(f"{root}/", "")
    return _UNIX_PATH.sub("", _WINDOWS_PATH.sub("", text))


def _releases(account: Account) -> list[str]:
    try:
        names = release_names(check_account(account.config_path))
    except ConfigurationError:
        return ["The config cannot be read."]
    lines = []
    for name in names:
        try:
            release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
        except (ReleaseError, sqlite3.Error, OSError) as exc:
            lines.append(f"{name}: its release cannot be read ({type(exc).__name__})")
            continue
        lines.append(f"{name}: release {release.release_id}, {', '.join(release.form.symbols)}")
    return lines


def report_text(account: Account, report: StoredReport, found: list[StoredIncident], version: str | None) -> str:
    """Markdown with the findings, the evidence and the versions, to hand to Claude."""
    lines = [
        f"# Atlas incident report: {account.label} trading, {day_words(date.fromisoformat(report.day))}",
        "",
        f"Made at {report.at} (UTC). Atlas version {version or 'not known'}, Python {platform.python_version()}.",
        "",
        "## Releases in the portfolio",
        "",
        *(f"- {line}" for line in _releases(account)),
        "",
        "## Findings",
        "",
    ]
    if not found:
        lines += ["No findings.", ""]
    for number, item in enumerate(found, start=1):
        subject = " ".join(part for part in (item.strategy, item.symbol) if part)
        lines += [
            f"### {number}. {item.check.replace('_', ' ')}{f' ({subject})' if subject else ''}",
            "",
            f"- Weight: {'serious' if item.serious else 'to know'}",
            f"- State: {STATUS_WORDS.get(item.status, item.status)}",
            f"- Expected: {item.expected}",
            f"- What happened: {item.happened}",
            f"- Why: {item.why}",
            f"- What to do: {item.action}",
        ]
        if item.note:
            lines.append(f"- Note of the operator: {item.note}")
        if item.evidence:
            # Indented, so that nothing in a line of a log is read as Markdown.
            lines += ["", "Evidence:", ""]
            lines += [f"    {row}" for entry in item.evidence for row in entry.splitlines()]
        lines.append("")
    if report.notes:
        lines += ["## Notes", "", *(f"- {note}" for note in report.notes), ""]
    return without_paths(scrub("\n".join(lines)))
