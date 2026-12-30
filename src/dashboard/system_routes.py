"""The System page, and the switches of the display."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Form, Request
from starlette.responses import Response

from src.dashboard.actions import ACTIONS, request_info, set_currency, set_theme
from src.dashboard.navigation import Page, Section
from src.dashboard.security import error_response
from src.dashboard.store import file_facts


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from starlette.responses import HTMLResponse

    from src.dashboard.own_db import OwnDatabase
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["PAGES", "router"]

PAGES: tuple[Page, ...] = (Page("System", "/system", Section.SYSTEM),)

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
