"""The Settings page of each account: weights, limits and alerts, and the way back (R31, R32, R66).

The dialog and the saving turn the form into a portfolio by ``settings_view.proposal()``.
What may be saved is decided by ``PortfolioFile.save()``, which the routes call through the
``ActionRunner``. Applying is the restart of the trading page.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Request
from starlette.exceptions import HTTPException

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
from src.dashboard.account_view import blocked_reason
from src.dashboard.actions import ActionFailed, ActionRefused, request_info
from src.dashboard.settings_view import (
    checked,
    history,
    lock_state,
    proposal,
    review,
    settings_form,
    undone,
)


if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.responses import HTMLResponse, Response

    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings_view import Review


__all__: list[str] = ["PAGES", "router"]

PAGES: tuple[Page, ...] = ()
"""Reached from the pages of an account."""

router = APIRouter()

_STATUS = {"done": 200, "refused": 400, "failed": 500}
_LIVE = "This is the LIVE account. It trades real money."
_NOT_OF_THE_FORM = ("confirmed", "larger_loss")


def _dashboard(request: Request, mode: str) -> Dashboard:
    dashboard: Dashboard = request.app.state.dashboard
    if mode not in dashboard.trading:
        raise HTTPException(404)
    return dashboard


async def _items(request: Request) -> list[tuple[str, str]]:
    """Every field of the form, also those that come more than once."""
    form = await request.form()
    return [(key, value) for key, value in form.multi_items() if isinstance(value, str)]


Items = Annotated[list[tuple[str, str]], Depends(_items)]


# ── Pages ────────────────────────────────────────────────────────────────


@router.get("/trading/{mode}/settings")
def settings_page(request: Request, mode: str) -> HTMLResponse:
    dashboard = _dashboard(request, mode)
    account = dashboard.trading[mode].account
    return dashboard.page(
        "settings.html",
        f"/trading/{mode}",
        title=f"Settings, {account.label.capitalize()}",
        account=account,
        form=settings_form(dashboard, mode),
        state=lock_state(dashboard, mode),
        history=history(dashboard, mode),
    )


@router.get("/parts/trading/{mode}/settings")
def state_part(request: Request, mode: str) -> HTMLResponse:
    """Who is in the way and whether a restart waits. It has no fields, so it can be refreshed."""
    dashboard = _dashboard(request, mode)
    return dashboard.render(
        "parts/settings_state.html", account=dashboard.trading[mode].account, state=lock_state(dashboard, mode)
    )


@router.get("/trading/{mode}/settings/form")
def form_part(request: Request, mode: str) -> HTMLResponse:
    """The fields, loaded again only after a change was saved.

    Not under ``/parts/``: there ``atlas.js`` puts back what was typed, which after a save or
    an undo would show the old entry in place of what the file says.
    """
    dashboard = _dashboard(request, mode)
    return dashboard.render("parts/settings_form.html", form=settings_form(dashboard, mode))


@router.get("/parts/trading/{mode}/settings/history")
def history_part(request: Request, mode: str) -> HTMLResponse:
    dashboard = _dashboard(request, mode)
    return dashboard.render("parts/settings_history.html", history=history(dashboard, mode))


# ── Dialogs ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Dialog:
    title: str
    lines: list[str]
    button: str | None
    """``None``: it cannot be done now, so there is only a button that closes."""
    url: str
    values: list[tuple[str, str]]
    target: str = "result-settings"
    blocked: list[str] | None = None
    tick: bool = False
    link: str | None = None


def _review_dialog(
    mode: str, title: str, button: str, url: str, values: list[tuple[str, str]], found: Review
) -> _Dialog:
    real = [_LIVE] if mode == "live" else []
    return _Dialog(
        title,
        [*real, *found.lines],
        None if found.blocked else button,
        url,
        values,
        blocked=found.blocked,
        tick=found.larger_loss,
        link=found.link,
    )


def _ask_change(dashboard: Dashboard, mode: str, items: list[tuple[str, str]]) -> _Dialog:
    values = [(key, value) for key, value in items if key not in _NOT_OF_THE_FORM]
    found = review(dashboard, mode, proposal(dashboard, mode, values))
    return _review_dialog(mode, "Check the changes", "Save", f"/trading/{mode}/settings/save", values, found)


def _ask_undo(dashboard: Dashboard, mode: str, _items: list[tuple[str, str]]) -> _Dialog:
    asked = undone(dashboard, mode)
    found = review(dashboard, mode, asked)
    values = [("stamp", asked.stamp)]
    return _review_dialog(mode, "Undo the last change", "Undo", f"/trading/{mode}/settings/undo", values, found)


def _ask_pause(dashboard: Dashboard, mode: str, _items: list[tuple[str, str]]) -> _Dialog:
    process = dashboard.trading[mode]
    file = dashboard.portfolios.get(mode)
    if file is None:
        msg = "This account has no portfolio file."
        raise ActionRefused(msg)
    names = list(process.not_paused(checked(process.account.config_path).execution.strategies))
    if (reason := blocked_reason(process.look())) is not None:
        raise ActionRefused(reason)
    if not names:
        msg = "No strategy has to be paused."
        raise ActionRefused(msg)
    real = [_LIVE] if mode == "live" else []
    lines = [
        f"These strategies are paused, one after the other: {', '.join(names)}.",
        "A paused strategy opens nothing more. Its orders that would open a position are cancelled.",
        "What it holds stays. Its stop-loss, target and closing rule go on. It stays paused until you resume it.",
    ]
    return _Dialog(
        "Pause them", [*real, *lines], "Pause", f"/trading/{mode}/settings/pause", [("name", n) for n in names]
    )


_DIALOGS = {"change": _ask_change, "undo": _ask_undo, "pause": _ask_pause}


@router.get("/trading/{mode}/settings/confirm/{command}")
def confirm(request: Request, mode: str, command: str) -> HTMLResponse:
    dashboard = _dashboard(request, mode)
    asking = _DIALOGS.get(command)
    if asking is None:
        raise HTTPException(404)
    try:
        asked = asking(dashboard, mode, request.query_params.multi_items())
    except ActionRefused as exc:
        return dashboard.render("parts/account_confirm.html", ask=None, title="Not possible", lines=[str(exc)])
    return dashboard.render("parts/settings_confirm.html", ask=asked)


# ── Commands ─────────────────────────────────────────────────────────────


def _answer(
    request: Request,
    dashboard: Dashboard,
    action: str,
    target: str,
    details: dict[str, object],
    function: Callable[[], str],
    *,
    confirmed: bool,
    saved: bool = False,
) -> Response:
    """Run the action and say how it went. After *saved* the fields are loaded again."""
    outcome = dashboard.actions.run(request_info(request), action, target, details, function, confirmed=confirmed)
    response = dashboard.render(
        "parts/account_result.html",
        _STATUS[outcome.status],
        status=outcome.status,
        message=outcome.result,
        link=None,
        link_words="",
    )
    events = "trading-changed, settings-saved" if saved and outcome.status == "done" else "trading-changed"
    response.headers["HX-Trigger"] = events
    return response


def _details(items: list[tuple[str, str]]) -> dict[str, object]:
    found: dict[str, object] = {}
    for key, value in items:
        if key not in ("stamp", "confirmed"):
            found[key] = f"{found[key]}, {value}" if key in found else value
    return found


@router.post("/trading/{mode}/settings/save")
def save(request: Request, mode: str, items: Items) -> Response:
    dashboard = _dashboard(request, mode)
    form = dict(items)
    process = dashboard.trading[mode]
    who = request_info(request).who

    def run() -> str:
        asked = proposal(dashboard, mode, items)
        return asked.file.save(
            asked.after,
            asked.stamp,
            who,
            not_paused=process.not_paused,
            larger_loss_confirmed=form.get("larger_loss") == "yes",
        )

    return _answer(
        request,
        dashboard,
        "portfolio.change",
        mode,
        _details(items),
        run,
        confirmed=form.get("confirmed") == "yes",
        saved=True,
    )


@router.post("/trading/{mode}/settings/undo")
def undo(request: Request, mode: str, items: Items) -> Response:
    dashboard = _dashboard(request, mode)
    form = dict(items)
    process = dashboard.trading[mode]
    who = request_info(request).who

    def run() -> str:
        asked = undone(dashboard, mode)
        return asked.file.save(
            asked.after,
            form.get("stamp", ""),
            who,
            not_paused=process.not_paused,
            larger_loss_confirmed=form.get("larger_loss") == "yes",
        )

    return _answer(
        request,
        dashboard,
        "portfolio.undo",
        mode,
        _details(items),
        run,
        confirmed=form.get("confirmed") == "yes",
        saved=True,
    )


def _pause_each(dashboard: Dashboard, mode: str, names: list[str]) -> str:
    """Pause each. One that fails does not stop the others, and the answer names all."""
    if not names or any(not NAME_PATTERN.fullmatch(n) or len(n) > NAME_MAX_LENGTH for n in names):
        msg = "There is no strategy to pause."
        raise ActionRefused(msg)
    client = dashboard.trading[mode].client
    done, failed = [], []
    for name in names:
        try:
            done.append(f"{name}: {client.pause(name)}")
        except (ActionRefused, ActionFailed) as exc:
            failed.append(f"{name}: {exc}")
    if not failed:
        return " ".join(done)
    words = ["Not every strategy was paused.", "Not paused:", *failed]
    if done:
        words += ["Paused:", *done]
    raise ActionFailed(" ".join(words))


@router.post("/trading/{mode}/settings/pause")
def pause(request: Request, mode: str, items: Items) -> Response:
    dashboard = _dashboard(request, mode)
    names = [value for key, value in items if key == "name"]
    return _answer(
        request,
        dashboard,
        "trading.pause",
        f"{mode} {', '.join(names)}",
        {},
        partial(_pause_each, dashboard, mode, names),
        confirmed=dict(items).get("confirmed") == "yes",
    )
