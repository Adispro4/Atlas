"""The pages of the incident reports, the note, "Solved", "Make a report now" and the text file (R53)."""

from __future__ import annotations

import logging
import sqlite3
from datetime import date
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Form, Request
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse, Response

from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.backtest_shared import day_words
from src.dashboard.comparer import COMPARED_MODES
from src.dashboard.incident_view import STATUS_WORDS, incident_list, report_of, report_text
from src.dashboard.incidents import scrub
from src.dashboard.security import error_response


if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.responses import HTMLResponse

    from src.dashboard.incidents import IncidentKeeper
    from src.dashboard.own_db import StoredIncident, StoredReport
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES = ()
"""Reached from the pages of an account."""

_MOST_NOTE = 2000
_MOST_NUMBER = 2**62

router = APIRouter()


def _account(request: Request, mode: str) -> tuple[Dashboard, Account]:
    dashboard: Dashboard = request.app.state.dashboard
    if mode not in dashboard.trading:
        raise HTTPException(404)
    return dashboard, dashboard.trading[mode].account


def _report(dashboard: Dashboard, mode: str, day: str) -> StoredReport:
    try:
        date.fromisoformat(day)
    except ValueError:
        raise HTTPException(404) from None
    found = report_of(dashboard.database, mode, day)
    if found is None:
        raise HTTPException(404)
    return found


@router.get("/trading/{mode}/incidents")
def incidents(request: Request, mode: str) -> HTMLResponse:
    dashboard, account = _account(request, mode)
    listing, problem = None, None
    try:
        listing = incident_list(dashboard.database, account)
    except sqlite3.Error as exc:
        logger.warning("The incidents cannot be read: %s", exc, extra=_DOMAIN)
        problem = f"The incident reports cannot be read: {exc}"
    return dashboard.page(
        "incidents.html",
        f"/trading/{mode}",
        title=f"Incidents, {account.label.capitalize()}",
        account=account,
        listing=listing,
        problem=problem,
        compared=mode in COMPARED_MODES,
    )


@router.get("/trading/{mode}/incidents/{day}")
def report(request: Request, mode: str, day: str) -> HTMLResponse:
    dashboard, account = _account(request, mode)
    found = _report(dashboard, mode, day)
    return dashboard.page(
        "incident_report.html",
        f"/trading/{mode}",
        title=f"Incidents of {day_words(date.fromisoformat(day))}",
        account=account,
        report=found,
        findings=dashboard.database.incidents(mode, day=day),
        states=STATUS_WORDS,
    )


@router.get("/trading/{mode}/incidents/{day}/text")
def text(request: Request, mode: str, day: str) -> Response:
    dashboard, account = _account(request, mode)
    found = _report(dashboard, mode, day)
    body = report_text(account, found, dashboard.database.incidents(mode, day=day), dashboard.version)
    name = f"atlas-incidents-{mode}-{found.day}.md"
    return PlainTextResponse(
        body, media_type="text/markdown", headers={"Content-Disposition": f'attachment; filename="{name}"'}
    )


def _carry_out(
    request: Request, action: str, target: str, function: Callable[[], str], details: dict[str, object] | None = None
) -> Response:
    dashboard: Dashboard = request.app.state.dashboard
    outcome = dashboard.actions.run(request_info(request), action, target, details or {}, function)
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    status = 400 if outcome.status == "refused" else 500
    return error_response(dashboard, request.headers, status, "Not done", outcome.result)


def _incident(dashboard: Dashboard, number: int) -> StoredIncident:
    found = dashboard.database.incident(number) if 0 < number <= _MOST_NUMBER else None
    if found is None:
        msg = "This finding is not there."
        raise ActionRefused(msg)
    return found


@router.post("/incidents/{number}/note")
def note(request: Request, number: int, note: Annotated[str, Form()] = "") -> Response:
    """Keep the note of the operator beside a finding."""
    dashboard: Dashboard = request.app.state.dashboard

    def save() -> str:
        _incident(dashboard, number)
        if len(note) > _MOST_NOTE:
            msg = f"A note has at most {_MOST_NOTE} characters."
            raise ActionRefused(msg)
        dashboard.database.set_incident_note(number, scrub(note.replace("\r\n", "\n").strip()))
        return "The note is saved."

    return _carry_out(request, "incidents.note", f"incident {number}", save)


@router.post("/incidents/{number}/solve")
def solve(request: Request, number: int) -> Response:
    dashboard: Dashboard = request.app.state.dashboard

    def mark() -> str:
        _incident(dashboard, number)
        if not dashboard.database.solve_incident(number):
            msg = "This finding is not open."
            raise ActionRefused(msg)
        return "Marked as solved."

    return _carry_out(request, "incidents.solve", f"incident {number}", mark)


@router.post("/trading/{mode}/incidents/make")
def make(request: Request, mode: str) -> Response:
    """Make the reports of the last sessions now."""
    _account(request, mode)
    keeper: IncidentKeeper = request.app.state.incidents
    return _carry_out(request, "incidents.report", mode, lambda: keeper.make(mode))
