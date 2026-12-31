"""The path of one strategy on the page of its steps, and setting it aside or taking that back (R69, R74).

The path is what ``research.py path`` answers. Setting aside and taking back use
``SetAsideStore``, as ``research.py define set-aside`` and ``take-back`` do, and
go through the ``ActionRunner``.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Form, Request
from starlette.exceptions import HTTPException
from starlette.responses import Response

from src.core.const import NAME_PATTERN
from src.core.definitions import DefinitionStore
from src.core.set_aside import MAX_REASON, SetAsideStore
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.security import error_response
from src.dashboard.step_words import READ_ERRORS, built_versions, database_of


if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.responses import HTMLResponse

    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES: tuple[Page, ...] = ()

router = APIRouter()


def _dashboard(request: Request) -> Dashboard:
    result: Dashboard = request.app.state.dashboard
    return result


@router.get("/parts/strategies/{name}/path")
async def path_part(request: Request, name: str) -> HTMLResponse:
    """The path of a strategy, its next action and the criteria. Loaded after the page of the steps."""
    dashboard = _dashboard(request)
    try:
        built_versions(dashboard, name)
    except READ_ERRORS as exc:
        logger.warning("The strategy cannot be read: %s", exc, extra=_DOMAIN)
        return dashboard.render(
            "parts/strategy_path.html", name=name, problem="The saved strategies cannot be read.", item=None,
            criteria=None,
        )  # fmt: skip
    answer = await request.app.state.path_cache.get(dashboard, name)
    item = answer.strategies.get(name)
    problem = answer.problem
    if problem is None and item is None:
        problem = "The overview of the strategies does not have this strategy."
    elif item is not None and item.problem is not None:
        problem, item = item.problem, None
    return dashboard.render("parts/strategy_path.html", name=name, problem=problem, item=item, criteria=answer.criteria)


# ── Setting aside and taking back ────────────────────────────────────────


@router.get("/strategies/{name}/confirm-set-aside")
def confirm_set_aside(request: Request, name: str) -> Response:
    """The dialog that asks for the reason."""
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    return _dashboard(request).render("parts/set_aside.html", name=name, most=MAX_REASON)


def _change(request: Request, action: str, name: str, work: Callable[[int], str], *, confirmed: bool) -> Response:
    """Change the newest version of the strategy, and load the page again."""
    dashboard = _dashboard(request)

    def run() -> str:
        try:
            newest = DefinitionStore(database_of(dashboard)).get(name)
            if newest is None or newest.deleted_at is not None:
                msg = f"There is no strategy {name}."
                raise ActionRefused(msg)
            return work(newest.version)
        except (sqlite3.Error, OSError) as exc:
            msg = "It could not be saved. The research database may be in use or damaged."
            raise ActionRefused(msg) from exc
        except ValueError as exc:
            text = str(exc)
            # The name of a strategy stays as it is written.
            msg = f"{text}." if text.startswith(name) else f"{text[:1].upper()}{text[1:]}."
            raise ActionRefused(msg) from exc

    outcome = dashboard.actions.run(request_info(request), action, name, {}, run, confirmed=confirmed)
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    status_code = 400 if outcome.status == "refused" else 500
    return error_response(dashboard, request.headers, status_code, "Not done", outcome.result)


@router.post("/strategies/{name}/set-aside")
def set_aside(
    request: Request, name: str, reason: Annotated[str, Form()] = "", confirmed: Annotated[str, Form()] = ""
) -> Response:
    """Set the newest version aside, with the reason."""
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    store = SetAsideStore(database_of(_dashboard(request)))

    def work(version: int) -> str:
        store.add(name, version, reason, created_by=request_info(request).who)
        return f"Set aside version {version} of {name}."

    return _change(request, "strategies.set_aside", name, work, confirmed=confirmed == "yes")


@router.post("/strategies/{name}/take-back")
def take_back(request: Request, name: str) -> Response:
    """Undo the decision to set the newest version aside."""
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    store = SetAsideStore(database_of(_dashboard(request)))

    def work(version: int) -> str:
        store.take_back(name, version)
        return f"Version {version} of {name} is no longer set aside."

    return _change(request, "strategies.take_back", name, work, confirmed=False)
