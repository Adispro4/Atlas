"""The page "Promote to live": the step from the paper account to real money (R23, R33, R72, R81).

The dashboard judges nothing. What is missing comes from ``research.py go-live
--dry-run``, and the step itself is ``research.py go-live``, which checks
everything again. It repeats a backtest, so it is a job of the queue. Nothing is
started by it, and the two switches that live trading needs are only shown.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Form, Request
from starlette.concurrency import run_in_threadpool

from src.core.const import NAME_PATTERN
from src.core.errors import ConfigurationError
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard.actions import ActionRefused
from src.dashboard.backtest_shared import day_words
from src.dashboard.jobs import RELEASE_GO_LIVE
from src.dashboard.preview_routes import short_research
from src.dashboard.promote_routes import account_of, not_twice, one_line, queue_job, refuse
from src.dashboard.settings import check_account


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse, Response

    from src.dashboard.jobs import JobQueue
    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES: tuple[Page, ...] = ()
"""The page is reached from the releases and from the steps of a strategy."""

router = APIRouter()

_RELEASE_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
_MAX_NOTE = 500
_WHAT = "preview of going live"
_BAD_NAME = "This is not the name of a release. Open a release on the Strategies page and press Promote to live there."
_UNREADABLE = "The releases cannot be read. The research database may be in use or damaged."


def _dashboard(request: Request) -> Dashboard:
    result: Dashboard = request.app.state.dashboard
    return result


def _ids(paper: Account, live: Account, name: str) -> tuple[str | None, str | None]:
    """The release in use under *name* on paper and in the live account. Raises ``ReleaseError``."""
    stores = (
        ReleaseStore.for_mode(paper.releases_db, "paper"),
        ReleaseStore.for_mode(live.releases_db, "live"),
    )
    on_paper, in_live = (store.get_id(name) if name in store.names() else None for store in stores)
    return on_paper, in_live


def _allow_live(live: Account) -> bool | None:
    """The switch in the config of the live account. ``None`` if that cannot be read."""
    try:
        return check_account(live.config_path).promotion.allow_live
    except ConfigurationError as exc:
        logger.warning("The config of the live account cannot be read: %s", exc, extra=_DOMAIN)
        return None


async def _preview(dashboard: Dashboard, paper: Account, live: Account, name: str) -> dict[str, Any]:
    """The answer of the dry run, or ``{"problem": why there is none}``. *name* must be a valid name."""
    arguments = [
        "go-live",
        name,
        f"--paper-config={paper.config_path}",
        f"--dashboard-db={dashboard.settings.own_database}",
        "--dry-run",
        "--json",
    ]
    _, answer = await short_research(live.config_path, arguments, _WHAT)
    if not answer["ok"]:
        return {"problem": " ".join(str(item["text"]) for item in answer["problems"])}
    return {"problem": None, **answer}


def _blocker(found: dict[str, Any]) -> str | None:
    """Why the button cannot be pressed."""
    if found["ready"]:
        return None
    if not found["enabled"]:
        return "Going live is switched off in the config of the live account. Only you can switch it on, by hand."
    if not all(one["passed"] for one in found["criteria"]):
        return "It cannot be promoted to live while something is missing."
    return "It cannot be promoted to live while there is a problem."


async def _state(dashboard: Dashboard, paper: Account, live: Account, name: str) -> dict[str, Any]:
    """Where the release stands: promoted already, what the dry run says, or why nothing is known."""
    try:
        on_paper, in_live = await run_in_threadpool(_ids, paper, live, name)
    except ReleaseError as exc:
        logger.warning("The releases cannot be read: %s", exc, extra=_DOMAIN)
        return {"problem": _UNREADABLE}
    if on_paper is not None and on_paper == in_live:
        return {"promoted": on_paper}
    found = await _preview(dashboard, paper, live, name)
    if found["problem"] is not None:
        return {"problem": found["problem"]}
    likely = found["likely"]
    reached = all(one["passed"] for one in found["criteria"])
    return {
        "preview": found,
        "likely": None if likely is None or reached else day_words(likely),
        "blocker": _blocker(found),
        "allow_live": found["enabled"],
    }


async def _context(dashboard: Dashboard, name: str, note: str) -> dict[str, Any]:
    live, paper = account_of(dashboard, "live"), account_of(dashboard, "paper")
    known_name = bool(NAME_PATTERN.fullmatch(name))
    context: dict[str, Any] = {
        "name": name,
        "note": note,
        "most": _MAX_NOTE,
        "known_name": known_name,
        "no_account": known_name and live is None,
        "problem": None if known_name else _BAD_NAME,
        "promoted": None,
        "preview": None,
        "likely": None,
        "blocker": None,
        "live_config": None,
        "allow_live": None,
        "allow_live_start": dashboard.settings.allow_live_start,
    }
    if not known_name or live is None:
        return context
    context["live_config"] = str(live.config_path)
    context["allow_live"] = await run_in_threadpool(_allow_live, live)
    if paper is None:
        return context | {"problem": "There is no paper account in config/dashboard.yaml."}
    return context | await _state(dashboard, paper, live, name)


@router.get("/releases/{name}/go-live")
async def go_live_page(request: Request, name: str, note: str = "") -> HTMLResponse:
    """What is missing, what would change, and the button."""
    dashboard = _dashboard(request)
    context = await _context(dashboard, name, note)
    return dashboard.page("go_live.html", "/strategies", 200, **context)


@router.get("/releases/{name}/go-live/confirm")
async def confirm_go_live(request: Request, name: str, release: str = "", note: str = "") -> Response:
    """The question to agree to before the step to live is queued."""
    dashboard = _dashboard(request)
    context = await _context(dashboard, name, note)
    found = context["preview"]
    if context["no_account"]:
        return refuse(dashboard, request, "There is no live account in config/dashboard.yaml.")
    if context["promoted"]:
        return refuse(dashboard, request, "It is promoted to live already.")
    if found is None:
        return refuse(dashboard, request, context["problem"])
    if found["release_id"] != release:
        return refuse(dashboard, request, f"Another release of {name} is on paper now. Load the page again.")
    if context["blocker"]:
        return refuse(dashboard, request, " ".join([context["blocker"], *found["problems"]]))
    return dashboard.render(
        "parts/go_live_confirm.html", name=name, release=release, note=note, start_share=found["start_share"]
    )


@router.post("/releases/{name}/go-live")
def go_live(
    request: Request,
    name: str,
    release: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    real_money: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    """Queue ``research.py go-live`` for exactly the release that the page showed."""
    dashboard = _dashboard(request)
    queue: JobQueue = request.app.state.jobs

    def add(action_id: int) -> int:
        if confirmed != "yes":
            msg = "This action needs to be confirmed."
            raise ActionRefused(msg)
        if real_money != "yes":
            msg = "Tick the box to say that you want to trade this release with real money."
            raise ActionRefused(msg)
        if not NAME_PATTERN.fullmatch(name) or not _RELEASE_ID.fullmatch(release):
            msg = "Not a name of a release or not its ID."
            raise ActionRefused(msg)
        live, paper = account_of(dashboard, "live"), account_of(dashboard, "paper")
        if live is None or paper is None:
            msg = "config/dashboard.yaml needs a paper and a live account for this."
            raise ActionRefused(msg)
        text = one_line(note, "note", _MAX_NOTE)
        try:
            on_paper, in_live = _ids(paper, live, name)
        except ReleaseError as exc:
            raise ActionRefused(_UNREADABLE) from exc
        if on_paper != release:
            msg = f"Release {release} of {name} is not the one on paper. Load the page again."
            raise ActionRefused(msg)
        if in_live == release:
            msg = "It is promoted to live already."
            raise ActionRefused(msg)
        not_twice(queue, RELEASE_GO_LIVE.name, name)
        arguments = [
            f"--config={live.config_path}",
            "go-live",
            name,
            f"--paper-config={paper.config_path}",
            f"--dashboard-db={dashboard.settings.own_database}",
            f"--release={release}",
            *([f"--note={text}"] if text else []),
            "--json",
        ]
        return queue.add(RELEASE_GO_LIVE.name, RELEASE_GO_LIVE.title, arguments, action_id)

    return queue_job(request, "releases.go_live", name, {"release": release}, add)
