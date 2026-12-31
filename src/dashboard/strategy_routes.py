"""The Strategies pages: the built strategies, and the builder (R56, R57, R59, R61).

The form is drawn in the browser from ``components_schema()``. What a strategy
may contain is decided by ``check_draft()`` and saved by ``save_draft()``, as
for the commands of ``research.py`` (R104). Every change goes through the
``ActionRunner``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from src.core.const import NAME_PATTERN
from src.core.definitions import DefinitionStore
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.navigation import Page, Section
from src.dashboard.promote_routes import released
from src.dashboard.security import error_response
from src.dashboard.step_words import symbol_of
from src.dashboard.strategy_templates import TEMPLATES, template_draft
from src.strategy.building import check_draft, save_draft
from src.strategy.changes import Change, changes_between
from src.strategy.definition import components_schema


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse

    from src.core.definitions import StoredDefinition
    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["MAX_BODY_BYTES", "PAGES", "router"]

PAGES: tuple[Page, ...] = (Page("Strategies", "/strategies", Section.RESEARCH),)

router = APIRouter()

MAX_BODY_BYTES = 256 * 1024
_MAX_WISH = 2000
_MAX_STRATEGY_NAME = 64
_MAX_NUMBER = 10**9
_IMPLEMENTATIONS = Path(__file__).resolve().parent.parent / "strategy" / "implementations"
_READ_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError)
"""What a database that is locked, broken or written by hand can raise when it is read."""
_UNREADABLE = "The saved strategies cannot be read. The research database may be in use or damaged."
_NEW = "new"
"""The address of the empty form, so no strategy can have this name."""

# The checks of a whole definition name no field. The form shows them beside the one that they are about.
_PLACES: tuple[tuple[str, str, str], ...] = (
    ("definition", r"the name ", "definition.name"),
    ("definition", r"the target of a short ", "definition.short.target"),
    ("definition", r"the stop-loss of a long ", "definition.long.stop"),
    ("definition", r"not a symbol: |a symbol is in the list twice", "definition.symbols"),
    ("definition", r"it holds ", "definition.hold"),
    ("definition", r"a fixed number ranks ", "definition.rank_by"),
    ("", r"choose the symbol |.* is not a symbol$|.* is the traded symbol", "symbol"),
)
# The messages of pydantic, in words for someone who does not program.
_WORDS: tuple[tuple[str, str], ...] = (
    (r"input should be a valid integer.*", "enter a whole number"),
    (r"input should be a valid number.*", "enter a number"),
    (r"input should be a finite number", "enter a number"),
    (r"(list|tuple) should have at least 1 item.*", "add at least one"),
    (r"(list|tuple) should have at least (\d+) items.*", r"add at least \2"),
    (r"(list|tuple) should have at most (\d+) items.*", r"use at most \2"),
    (r"string should have at least 1 character", "enter a text"),
    (r"string should have at most (\d+) characters", r"use at most \1 characters"),
    (r"input should be greater than or equal to (.*)", r"use at least \1"),
    (r"input should be less than or equal to (.*)", r"use at most \1"),
    (r"input should be (greater|less) than (.*)", r"it must be \1 than \2"),
    (r"input should be (.*)", r"it must be \1"),
)


def _store(dashboard: Dashboard) -> DefinitionStore:
    return DefinitionStore(Path(dashboard.settings.research.storage.strategy_registry_db).resolve())


def _dashboard(request: Request) -> Dashboard:
    result: Dashboard = request.app.state.dashboard
    return result


def _plain(problem: dict[str, str]) -> dict[str, str]:
    """A problem of ``check_draft`` beside the field that it is about, in plain words."""
    field, text = problem["field"], problem["text"]
    for where, pattern, place in _PLACES:
        if field == where and re.match(pattern, text):
            field = place
            break
    for pattern, replacement in _WORDS:
        if re.fullmatch(pattern, text):
            text = re.sub(pattern, replacement, text)
            break
    return {"field": field, "text": text}


# ── The list ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Row:
    name: str
    version: int
    symbol: str
    decides: str
    idea: str
    created_by: str
    batch: str
    saved: str
    market_symbol: str
    """One of its symbols, which says on which exchange it trades."""


def _row(item: StoredDefinition) -> _Row:
    ranked = item.kind == "ranked"
    symbol = f"{len(item.definition.get('symbols', ()))} symbols" if ranked else item.symbol
    decides = str(item.definition.get("frequency", "")) if ranked else item.schedule
    return _Row(
        item.name,
        item.version,
        symbol,
        decides.capitalize(),
        item.idea,
        item.created_by,
        item.batch or "",
        item.created_at,
        symbol_of(item.definition, item.symbol),
    )


def _listed(dashboard: Dashboard, by: str, batch: str) -> dict[str, Any]:
    """The rows of the list after the filters, and what the filters offer."""
    rows: list[_Row] = []
    problem = None
    try:
        rows = [_row(item) for item in _store(dashboard).newest()]
    except _READ_ERRORS:
        problem = _UNREADABLE
    return {
        "rows": [row for row in rows if by in ("", row.created_by) and batch in ("", row.batch)],
        "total": len(rows),
        "creators": sorted({row.created_by for row in rows}),
        "batches": sorted({row.batch for row in rows if row.batch}),
        "by": by,
        "batch": batch,
        "problem": problem,
    }


@router.get("/strategies")
def strategies(request: Request, by: str = "", batch: str = "", deleted: str = "") -> HTMLResponse:
    """The built strategies, the newest version of each, and what is wished for."""
    dashboard = _dashboard(request)
    wish_problem = None
    listed = _listed(dashboard, by, batch)
    releases, release_problem = released(dashboard)
    try:
        wishes = dashboard.database.wishes()
    except sqlite3.Error:
        wishes, wish_problem = [], "The wishes cannot be read."
    return dashboard.page(
        "strategies.html",
        "/strategies",
        deleted=deleted if NAME_PATTERN.fullmatch(deleted) else "",
        wishes=wishes,
        wish_problem=wish_problem,
        releases=releases,
        release_problem=release_problem,
        stands=None,
        stands_query=urlencode({"by": by, "batch": batch}),
        **listed,
    )


@router.get("/parts/strategies/path")
async def strategies_path(request: Request, by: str = "", batch: str = "") -> HTMLResponse:
    """The table of the list again, with where each strategy stands. Loaded after the page."""
    dashboard = _dashboard(request)
    listed = await run_in_threadpool(_listed, dashboard, by, batch)
    stands = await request.app.state.path_cache.get(dashboard)
    return dashboard.render("parts/strategies_table.html", stands=stands, stands_query="", **listed)


# ── The builder ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Version:
    item: StoredDefinition
    changes: list[Change]
    shown: bool


def _builder(
    dashboard: Dashboard,
    title: str,
    data: dict[str, Any],
    *,
    versions: list[_Version] | None = None,
    steps_of: str | None = None,
    notices: list[str] | None = None,
    problem: str | None = None,
) -> HTMLResponse:
    return dashboard.page(
        "builder.html",
        "/strategies",
        title=title,
        data={"schema": components_schema(), **data},
        versions=versions or [],
        steps_of=steps_of,
        notices=notices or [],
        problem=problem,
    )


def _form_draft(item: StoredDefinition) -> dict[str, Any]:
    """A stored version as the form starts with it. The note is about the next version, and that is the operator's."""
    draft: dict[str, Any] = {
        "definition": dict(item.definition),
        "symbol": item.symbol,
        "schedule": item.schedule,
        "idea": item.idea,
        "note": "",
        "created_by": "operator",
    }
    if item.batch is not None:
        draft["batch"] = item.batch
    return draft


def _number(text: str) -> int | None:
    """A version number in an address, or ``None`` for no number. 404 for anything else."""
    if not text:
        return None
    if not (text.isascii() and text.isdigit() and len(text) < len(str(_MAX_NUMBER))):
        raise HTTPException(404)
    return int(text)


@router.get("/strategies/new")
def new_strategy(
    request: Request, kind: str = "", template: str = "", copy: str = "", version: str = ""
) -> HTMLResponse:
    """An empty form, a template, or a copy. Without any of them, the choice between these."""
    dashboard = _dashboard(request)
    if copy:
        number = _number(version)
        if not NAME_PATTERN.fullmatch(copy):
            raise HTTPException(404)
        try:
            origin = _store(dashboard).get(copy, number)
        except _READ_ERRORS:
            return _builder(dashboard, "Copy a strategy", {}, problem=_UNREADABLE)
        if origin is None:
            raise HTTPException(404)
        draft = _form_draft(origin)
        draft["definition"]["name"] = f"{copy}_copy"[:_MAX_STRATEGY_NAME]
        # A deleted strategy cannot be named as the origin, see save_draft().
        source = copy if origin.deleted_at is None else None
        return _builder(
            dashboard,
            f"Copy of {copy}",
            {"draft": draft, "fresh": False, "opened": None, "copied_from": source},
            notices=[f"A copy of {copy}, version {origin.version}. It is not saved yet."],
        )
    if template:
        started = template_draft(template)
        if started is None:
            raise HTTPException(404)
        return _builder(
            dashboard,
            "New strategy",
            {"draft": started, "fresh": False, "opened": None, "copied_from": None},
            notices=["From a template. Change what you like, then give it a name."],
        )
    if kind in ("single", "ranked"):
        empty = {"definition": {"kind": kind}}
        return _builder(dashboard, "New strategy", {"draft": empty, "fresh": True, "opened": None, "copied_from": None})
    return dashboard.page("builder_start.html", "/strategies", templates=TEMPLATES)


@router.get("/strategies/{name}")
def strategy(request: Request, name: str, version: str = "", saved: str = "", unchanged: str = "") -> HTMLResponse:
    """One strategy in the form, with its versions beside it."""
    dashboard = _dashboard(request)
    number = _number(version)
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    try:
        stored = _store(dashboard).versions(name)
        if not stored:
            raise HTTPException(404)
        newest = stored[0]
        deleted = newest.deleted_at is not None
        if number is None:
            if deleted:
                raise HTTPException(404)
            shown = newest
        else:
            found = next((item for item in stored if item.version == number), None)
            if found is None:
                raise HTTPException(404)
            shown = found
        versions = [
            _Version(item, changes_between(before, item) if before else [], item.version == shown.version)
            for item, before in zip(stored, [*stored[1:], None], strict=True)
        ]
    except _READ_ERRORS:
        return _builder(dashboard, name, {}, problem=_UNREADABLE)

    notices = []
    if _number(saved) is not None:
        notices.append(f"Saved as version {saved}.")
    if _number(unchanged) is not None:
        notices.append(
            f"Nothing that decides the trades or the idea changed, so no new version was made. "
            f"It is still version {unchanged}. A note or batch on its own is not saved."
        )
    if deleted:
        notices.append("This strategy is deleted. Saving brings it back as a new version.")
    elif shown.version != newest.version:
        notices.append(f"This is version {shown.version}, not the newest. Saving makes a new version from it.")
    return _builder(
        dashboard,
        name,
        {
            "draft": _form_draft(shown),
            "fresh": False,
            "opened": None if deleted else name,
            "copied_from": None,
        },
        versions=versions,
        steps_of=None if deleted else name,
        notices=notices,
    )


# ── Changes that send JSON ───────────────────────────────────────────────


def _refusal(status_code: int, message: str, problems: list[dict[str, str]] | None = None) -> JSONResponse:
    return JSONResponse({"ok": False, "message": message, "problems": problems or []}, status_code=status_code)


async def _json_object(request: Request) -> dict[str, Any] | JSONResponse:
    """The body as a JSON object of at most ``MAX_BODY_BYTES``, or the answer that refuses it."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return _refusal(415, "The page must send JSON.")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return _refusal(413, "The strategy is too large.")
    try:
        values = json.loads(body)
    except (ValueError, RecursionError):
        return _refusal(400, "The page did not send JSON.")
    return values if isinstance(values, dict) else _refusal(400, "The page must send a JSON object.")


def _check(values: dict[str, Any]) -> JSONResponse:
    draft, problems = check_draft(values)
    if draft is None:
        return JSONResponse(
            {"ok": False, "text": [], "bars_needed": None, "problems": [_plain(item) for item in problems]}
        )
    return JSONResponse(
        {"ok": True, "text": draft.describe(), "bars_needed": draft.definition.bars_needed, "problems": []}
    )


@router.post("/strategies/check")
async def check(request: Request) -> Response:
    """What is wrong with the draft, or what it does in words."""
    values = await _json_object(request)
    if isinstance(values, JSONResponse):
        return values
    return await run_in_threadpool(_check, values)


def _save(request: Request, values: dict[str, Any]) -> JSONResponse:
    dashboard = _dashboard(request)
    opened, copied_from = values.pop("opened", None), values.pop("copied_from", None)
    if not all(
        item is None or (isinstance(item, str) and NAME_PATTERN.fullmatch(item)) for item in (opened, copied_from)
    ):
        return _refusal(400, "The page sent a name that is not one.")
    definition = values.get("definition")
    name = definition.get("name") if isinstance(definition, dict) else None
    target = name[:_MAX_STRATEGY_NAME] if isinstance(name, str) and name else "-"
    problems: list[dict[str, str]] = []
    answer: dict[str, Any] = {}

    def refuse(field: str, text: str) -> ActionRefused:
        problems.append({"field": field, "text": text})
        return ActionRefused(text[:1].upper() + text[1:])

    def run() -> str:
        draft, found = check_draft(values)
        if draft is None:
            problems.extend(_plain(item) for item in found)
            msg = "It is not saved, because something is missing or does not fit."
            raise ActionRefused(msg)
        wanted = draft.definition.name
        if wanted == _NEW:
            raise refuse("definition.name", "the name 'new' is used by the dashboard. Choose another one")
        store = _store(dashboard)
        try:
            before = store.get(wanted)
            if before is not None and opened != wanted:
                raise refuse(
                    "definition.name",
                    f"there is already a strategy {wanted}. Choose another name, or open it to change it",
                )
            stored = save_draft(draft, store, implementations=_IMPLEMENTATIONS, copied_from=copied_from)
        except (sqlite3.Error, OSError, json.JSONDecodeError) as exc:
            msg = "It could not be saved. The research database may be in use or damaged."
            raise ActionRefused(msg) from exc
        except ValueError as exc:
            field = "definition.name" if "written as code" in str(exc) else ""
            raise refuse(field, str(exc)) from exc
        unchanged = before is not None and stored.version == before.version
        query = urlencode({"unchanged" if unchanged else "saved": stored.version})
        answer.update(
            name=stored.name, version=stored.version, unchanged=unchanged, url=f"/strategies/{stored.name}?{query}"
        )
        if unchanged:
            return f"Nothing changed. {stored.name} stays at version {stored.version}."
        return f"Saved {stored.name} as version {stored.version}."

    outcome = dashboard.actions.run(request_info(request), "strategies.save", target, {"copied_from": copied_from}, run)
    if outcome.status == "done":
        return JSONResponse({"ok": True, "message": outcome.result, "problems": [], **answer})
    return _refusal(422 if outcome.status == "refused" else 500, outcome.result, problems)


@router.post("/strategies/save")
async def save(request: Request) -> Response:
    """Save the draft as a version (R59)."""
    values = await _json_object(request)
    if isinstance(values, JSONResponse):
        return values
    return await run_in_threadpool(_save, request, values)


def _wish(request: Request, values: dict[str, Any]) -> JSONResponse:
    dashboard = _dashboard(request)
    text, name = values.get("text"), values.get("strategy", "")
    wished = text.strip() if isinstance(text, str) else ""
    about = name.strip() if isinstance(name, str) else ""

    def run() -> str:
        if not wished:
            msg = "Write what you want to express."
            raise ActionRefused(msg)
        if len(wished) > _MAX_WISH:
            msg = f"Use at most {_MAX_WISH:,} characters."
            raise ActionRefused(msg)
        if len(about) > _MAX_STRATEGY_NAME:
            msg = f"The name of the strategy has at most {_MAX_STRATEGY_NAME} characters."
            raise ActionRefused(msg)
        dashboard.database.add_wish(wished, about)
        return "Saved. You find it below the list of strategies."

    outcome = dashboard.actions.run(
        request_info(request), "strategies.wish", about[:_MAX_STRATEGY_NAME] or "-", {}, run
    )
    if outcome.status == "done":
        return JSONResponse({"ok": True, "message": outcome.result})
    return _refusal(422 if outcome.status == "refused" else 500, outcome.result)


@router.post("/strategies/wish")
async def wish(request: Request) -> Response:
    """Save what the builder cannot express yet (R61)."""
    values = await _json_object(request)
    if isinstance(values, JSONResponse):
        return values
    return await run_in_threadpool(_wish, request, values)


# ── Changes of the list ──────────────────────────────────────────────────


def _not_done(dashboard: Dashboard, request: Request, status: str, message: str) -> Response:
    return error_response(dashboard, request.headers, 400 if status == "refused" else 500, "Not done", message)


@router.post("/strategies/wishes/{wish_id}/done")
def wish_done(request: Request, wish_id: int) -> Response:
    """Mark a wish as done."""
    dashboard = _dashboard(request)

    def run() -> str:
        if not 0 < wish_id <= _MAX_NUMBER or not dashboard.database.finish_wish(wish_id):
            msg = "This wish is already done, or it is not there."
            raise ActionRefused(msg)
        return "Marked as done."

    outcome = dashboard.actions.run(request_info(request), "strategies.wish_done", f"wish {wish_id}", {}, run)
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    return _not_done(dashboard, request, outcome.status, outcome.result)


@router.get("/strategies/{name}/confirm-delete")
def confirm_delete(request: Request, name: str) -> Response:
    """The sentence to agree to before a strategy is deleted."""
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    return _dashboard(request).render(
        "parts/confirm.html",
        title=f"Delete {name}",
        sentence=(
            f"{name} leaves the list. Its versions, its backtest runs and its releases stay, "
            "and a release that trades goes on trading."
        ),
        url=f"/strategies/{name}/delete",
        values={},
        button="Delete",
    )


@router.post("/strategies/{name}/delete")
def delete(request: Request, name: str, confirmed: Annotated[str, Form()] = "") -> Response:
    """Hide a strategy from the list."""
    dashboard = _dashboard(request)
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)

    def run() -> str:
        try:
            found = _store(dashboard).delete(name)
        except _READ_ERRORS as exc:
            msg = "It could not be deleted. The research database may be in use or damaged."
            raise ActionRefused(msg) from exc
        if not found:
            msg = f"There is no strategy {name}."
            raise ActionRefused(msg)
        return f"Deleted {name}."

    outcome = dashboard.actions.run(
        request_info(request), "strategies.delete", name, {}, run, confirmed=confirmed == "yes"
    )
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Redirect": f"/strategies?deleted={name}"})
    return _not_done(dashboard, request, outcome.status, outcome.result)
