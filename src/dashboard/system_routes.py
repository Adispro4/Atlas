"""The System pages: files and actions, logs, databases, clean-up, and the switches of the display."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from starlette.exceptions import HTTPException
from starlette.responses import Response

from src.dashboard import cleanup
from src.dashboard.actions import ACTIONS, request_info, set_currency, set_theme
from src.dashboard.formatting import file_size
from src.dashboard.log_lines import LEVELS, find_log_files, read_log_page
from src.dashboard.navigation import Page, Section
from src.dashboard.security import error_response
from src.dashboard.store import file_facts, list_tables, read_table_page


if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.responses import HTMLResponse

    from src.dashboard.jobs import JobQueue
    from src.dashboard.log_lines import LogFile
    from src.dashboard.own_db import OwnDatabase
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["PAGES", "router"]

PAGES: tuple[Page, ...] = (
    Page("System", "/system", Section.SYSTEM),
    Page("Logs", "/system/logs", Section.SYSTEM),
    Page("Databases", "/system/databases", Section.SYSTEM),
    Page("Clean-up", "/system/clean-up", Section.SYSTEM),
)

router = APIRouter()


@dataclass(frozen=True)
class _File:
    name: str
    path: Path
    size: int | None
    modified: datetime | None


def _files(named: list[tuple[str, Path]]) -> list[_File]:
    result = []
    for name, path in named:
        facts = file_facts(path)
        modified = None if facts.modified is None else datetime.fromtimestamp(facts.modified, UTC)
        result.append(_File(name, path, facts.size, modified))
    return result


def _in_words(details: str) -> str:
    """The details of an action, such as ``value: USD``."""
    return ", ".join(f"{key}: {value}" for key, value in json.loads(details).items())


def _account_files(account: Account) -> list[_File]:
    return _files(
        [
            ("Config", account.config_path),
            ("State database", account.state_db),
            ("Audit database", account.audit_db),
            ("Log", account.log_file),
            ("Kill switch", account.kill_switch_file),
        ]
    )


@router.get("/system")
def system(request: Request) -> HTMLResponse:
    """This process, the files of each account, and the last actions."""
    dashboard: Dashboard = request.app.state.dashboard
    settings = dashboard.settings
    return dashboard.page(
        "system.html",
        "/system",
        started_at=dashboard.started_at,
        version=dashboard.version,
        url=settings.url,
        accounts=[(account, _account_files(account)) for account in settings.accounts],
        own_files=_files(
            [("Research config", settings.research_config_path), ("Dashboard database", settings.own_database)]
        ),
        actions=[(action, _in_words(action.details)) for action in dashboard.database.recent_actions()],
        descriptions={name: action.description for name, action in ACTIONS.items()},
    )


# ── Logs ─────────────────────────────────────────────────────────────────

_MOST_SEARCH = 200


def _log_choices(dashboard: Dashboard) -> dict[str, dict[str, LogFile]]:
    """The logs to choose from: by name, then by the value of the form, the newest first.

    Only these can be read. Nothing from the address is ever made into a path.
    """
    choices: dict[str, dict[str, LogFile]] = {}
    for number, folder in enumerate(cleanup.log_folders(dashboard.settings), start=1):
        files = find_log_files(folder)
        # Two folders can each have a log of the same name.
        labels = {log.name: log.name if log.name not in choices else f"{log.name} (folder {number})" for log in files}
        for log in sorted(files, key=lambda f: (f.name, f.day is None, f.day or date.min), reverse=True):
            label = labels[log.name]
            key = label if log.day is None else f"{label}:{log.day.isoformat()}"
            choices.setdefault(label, {})[key] = log
    return dict(sorted(choices.items()))


def _time_of_day(text: str) -> time | None:
    if not text:
        return None
    try:
        value = time.fromisoformat(text)
    except ValueError:
        raise HTTPException(400) from None
    if value.tzinfo is not None:
        raise HTTPException(400)
    return value.replace(second=0, microsecond=0)


@router.get("/system/logs")
def logs(request: Request) -> HTMLResponse:
    """The lines of one log file, the newest first."""
    dashboard: Dashboard = request.app.state.dashboard
    zone = dashboard.settings.time_zone
    asked = request.query_params
    level, text = asked.get("level", ""), asked.get("q", "")[:_MOST_SEARCH]
    start, end, before = asked.get("from", ""), asked.get("to", ""), asked.get("before", "")
    if (level and level not in LEVELS) or (before and not (before.isascii() and before.isdecimal())):
        raise HTTPException(400)
    choices = _log_choices(dashboard)
    every = {key: log for files in choices.values() for key, log in files.items()}
    chosen = asked.get("file", "")
    if chosen and chosen not in every:
        raise HTTPException(404)
    if not chosen and every:
        preferred = [f"live_{account.mode}" for account in dashboard.settings.accounts]
        chosen = next((name for name in preferred if name in every), next(iter(every)))
    page = None
    if chosen:
        page = read_log_page(
            every[chosen].path,
            zone=zone,
            before=int(before[:18]) if before else None,
            level=level or None,
            text=text,
            start=_time_of_day(start),
            end=_time_of_day(end),
        )
    filters = {"file": chosen, "level": level, "q": text, "from": start, "to": end}
    query = {name: value for name, value in filters.items() if value}
    older = None
    if page is not None and page.older is not None:
        older = "/system/logs?" + urlencode({**query, "before": page.older})
    lines = []
    for line in page.lines if page is not None else ():
        local = line.at.astimezone(zone)
        lines.append((line, line.at.isoformat(), f"{local.day} {local:%b %Y, %H:%M:%S}"))
    return dashboard.page(
        "logs.html",
        "/system/logs",
        choices=choices,
        chosen=chosen,
        chosen_path=every[chosen].path if chosen else None,
        levels=LEVELS,
        filters=filters,
        filtered=any((level, text, start, end)),
        page=page,
        lines=lines,
        older=older,
        newest="/system/logs?" + urlencode(query) if before else None,
        zone=zone.key,
    )


# ── Databases ────────────────────────────────────────────────────────────


def _databases(dashboard: Dashboard) -> dict[str, tuple[str, Path]]:
    """The databases that are shown: key in the address, title and file. No other file can be asked for."""
    settings = dashboard.settings
    found = [
        ("dashboard", "Dashboard", settings.own_database),
        ("research", "Research: strategies and backtests", Path(settings.research.storage.strategy_registry_db)),
    ]
    for account in settings.accounts:
        label = account.label.capitalize() if account.mode != "dry_run" else "Dry run"
        found.append((f"{account.mode}-state", f"{label}: state", account.state_db))
        found.append((f"{account.mode}-audit", f"{label}: audit", account.audit_db))
        found.append((f"{account.mode}-releases", f"{label}: releases", account.releases_db))
    result: dict[str, tuple[str, Path]] = {}
    paths: set[Path] = set()
    for key, title, path in found:
        resolved = path.resolve()
        if resolved not in paths:
            paths.add(resolved)
            result[key] = (title, resolved)
    return result


def _unreadable(exc: Exception) -> str:
    return f"This file cannot be read: {exc}"


@router.get("/system/databases")
def databases(request: Request) -> HTMLResponse:
    """The tables of every database, or the rows of one table."""
    dashboard: Dashboard = request.app.state.dashboard
    if "file" in request.query_params or "table" in request.query_params:
        return _table(request, dashboard)
    files = []
    for key, (title, path) in _databases(dashboard).items():
        tables, problem = [], None
        if not path.exists():
            problem = "Not there yet."
        else:
            try:
                tables = [
                    (table, "/system/databases?" + urlencode({"file": key, "table": table.name}))
                    for table in list_tables(path)
                ]
            except (sqlite3.Error, OSError) as exc:
                problem = _unreadable(exc)
        files.append((title, path, tables, problem))
    return dashboard.page("databases.html", "/system/databases", files=files)


def _table(request: Request, dashboard: Dashboard) -> HTMLResponse:
    asked = request.query_params
    key, table = asked.get("file", ""), asked.get("table", "")
    column, how, value = asked.get("column", ""), asked.get("how", "is"), asked.get("text", "")
    number = asked.get("page", "1")
    known = _databases(dashboard)
    if key not in known:
        raise HTTPException(404)
    if how not in ("is", "contains") or not (number.isascii() and number.isdecimal() and 0 < int(number[:8]) < 10**6):
        raise HTTPException(400)
    title, path = known[key]
    page_number = int(number)
    rows, problem = None, None
    if not path.exists():
        problem = "This file is not there yet."
    else:
        try:
            rows = read_table_page(
                path, table, column=column, contains=how == "contains", value=value, page=page_number
            )
        except LookupError:
            raise HTTPException(404) from None
        except ValueError:
            raise HTTPException(400) from None
        except (sqlite3.Error, OSError) as exc:
            problem = _unreadable(exc)
    filters = {"file": key, "table": table}
    if column:
        filters |= {"column": column, "how": how, "text": value}

    def link(target: int) -> str:
        return "/system/databases?" + urlencode({**filters, "page": target})

    return dashboard.page(
        "database_table.html",
        "/system/databases",
        title=title,
        file=key,
        table=table,
        column=column,
        how=how,
        value=value,
        rows=rows,
        problem=problem or (rows.problem if rows else None),
        number=page_number,
        newer=link(page_number - 1) if page_number > 1 else None,
        older=link(page_number + 1) if rows is not None and rows.more else None,
    )


# ── Clean-up ─────────────────────────────────────────────────────────────


def _old(request: Request) -> tuple[Dashboard, JobQueue, cleanup.Ages, list[cleanup.OldItem]]:
    dashboard: Dashboard = request.app.state.dashboard
    jobs: JobQueue = request.app.state.jobs
    ages = cleanup.read_ages(dashboard.database)
    return dashboard, jobs, ages, cleanup.find_old(dashboard.settings, jobs, ages)


def _number_and_size(items: list[cleanup.OldItem]) -> str:
    return f"{len(items)} item{'' if len(items) == 1 else 's'}, {file_size(sum(item.size for item in items))}"


@router.get("/system/clean-up")
def clean_up(request: Request) -> HTMLResponse:
    """What is old enough to delete."""
    dashboard, _, ages, items = _old(request)
    grouped = {group: [item for item in items if item.group is group] for group in cleanup.Group}
    days = {cleanup.Group.LOGS: ages.logs, cleanup.Group.JOBS: ages.jobs, cleanup.Group.BACKUPS: ages.backups}
    return dashboard.page(
        "clean_up.html",
        "/system/clean-up",
        groups=[(group.value, days[group], _number_and_size(found), found) for group, found in grouped.items()],
        total=_number_and_size(items),
        anything=bool(items),
        shown=cleanup.fingerprint(items),
        ages=ages,
    )


@router.get("/system/clean-up/confirm")
def clean_up_confirm(request: Request, shown: str = "") -> HTMLResponse:
    """The dialog before deleting."""
    dashboard, _, _, items = _old(request)
    if not items or cleanup.fingerprint(items) != shown:
        return dashboard.render(
            "parts/account_confirm.html",
            ask=None,
            title="Not possible",
            lines=["The list has changed since the page showed it. Reload the page and look at it again."],
        )
    ask = SimpleNamespace(
        url="/system/clean-up/delete",
        target="clean-up-result",
        values={"shown": shown},
        button="Delete",
        quantity=None,
        drift=False,
        note=None,
        note_needed=False,
        tick=False,
    )
    lines = [f"{_number_and_size(items)} will be deleted for good. This cannot be undone."]
    return dashboard.render("parts/account_confirm.html", ask=ask, title="Delete old files", lines=lines)


@router.post("/system/clean-up/delete")
def clean_up_delete(
    request: Request, shown: Annotated[str, Form()] = "", confirmed: Annotated[str, Form()] = ""
) -> HTMLResponse:
    """Delete what the page showed."""
    dashboard, jobs, ages, items = _old(request)

    def run() -> str:
        count, size, failed = cleanup.delete(dashboard.settings, jobs, ages, shown)
        done = f"Deleted {count} item{'' if count == 1 else 's'}, {file_size(size)}."
        return f"{done} {cleanup.failures_in_words(failed)}".strip()

    outcome = dashboard.actions.run(
        request_info(request),
        "system.clean_up",
        "dashboard",
        {"items": len(items), "size": file_size(sum(item.size for item in items))},
        run,
        confirmed=confirmed == "yes",
    )
    return dashboard.render(
        "parts/account_result.html",
        status=outcome.status,
        message=outcome.result,
        link="/system/clean-up",
        link_words="Show the list again",
    )


@router.post("/system/clean-up/ages")
def clean_up_ages(
    request: Request,
    logs: Annotated[str, Form()] = "",
    jobs: Annotated[str, Form()] = "",
    backups: Annotated[str, Form()] = "",
) -> Response:
    """Change from which age on something is old."""
    dashboard: Dashboard = request.app.state.dashboard
    outcome = dashboard.actions.run(
        request_info(request),
        "system.clean_up_ages",
        "dashboard",
        {"logs": logs[:10], "runs": jobs[:10], "backups": backups[:10]},
        partial(cleanup.save_ages, dashboard.database, logs, jobs, backups),
    )
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    status_code = 400 if outcome.status == "refused" else 500
    return error_response(dashboard, request.headers, status_code, "Not changed", outcome.result)


def _switch(request: Request, name: str, value: str, apply: Callable[[OwnDatabase, str], str]) -> Response:
    dashboard: Dashboard = request.app.state.dashboard
    outcome = dashboard.actions.run(
        request_info(request), name, "dashboard", {"value": value}, partial(apply, dashboard.database, value)
    )
    if outcome.status == "done":
        # The whole page is drawn again, because the choice changes all of it.
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    status_code = 400 if outcome.status == "refused" else 500
    return error_response(dashboard, request.headers, status_code, "Not changed", outcome.result)


@router.post("/settings/currency")
def change_currency(request: Request, value: Annotated[str, Form()]) -> Response:
    """Show money in GBP or USD."""
    return _switch(request, "display.currency", value, set_currency)


@router.post("/settings/theme")
def change_theme(request: Request, value: Annotated[str, Form()]) -> Response:
    """Show the pages light or dark."""
    return _switch(request, "display.theme", value, set_theme)
