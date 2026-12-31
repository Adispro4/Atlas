"""The Drift pages of each account. They only read, and a prompt is answered on the Overview."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
from src.dashboard.drift_view import drift_list, drift_names_of, drift_strategy, series_of, values_table


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse

    from src.dashboard.drift_view import DriftCache
    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["PAGES", "router"]

PAGES = ()
"""Reached from the pages of an account."""

router = APIRouter()


def _account(request: Request, mode: str) -> tuple[Dashboard, DriftCache]:
    dashboard: Dashboard = request.app.state.dashboard
    if mode not in dashboard.trading:
        raise HTTPException(404)
    return dashboard, request.app.state.drift_cache


def _strategy(request: Request, mode: str, name: str) -> tuple[Dashboard, DriftCache]:
    """404 for an account or a strategy that nothing knows."""
    dashboard, cache = _account(request, mode)
    if len(name) > NAME_MAX_LENGTH or not NAME_PATTERN.fullmatch(name) or name not in drift_names_of(dashboard, mode):
        raise HTTPException(404)
    return dashboard, cache


@router.get("/trading/{mode}/drift")
def drift(request: Request, mode: str) -> HTMLResponse:
    dashboard, cache = _account(request, mode)
    page = drift_list(dashboard, mode, cache)
    title = f"Drift, {page.account.label.capitalize()}"
    return dashboard.page("drift.html", f"/trading/{mode}", title=title, page=page)


@router.get("/trading/{mode}/drift/{name}")
def one(request: Request, mode: str, name: str) -> HTMLResponse:
    dashboard, cache = _strategy(request, mode, name)
    page = drift_strategy(dashboard, mode, name, cache)
    return dashboard.page(
        "drift_strategy.html",
        f"/trading/{mode}",
        title=f"Drift of {name}",
        page=page,
        address=f"/trading/{mode}/drift/{quote(name, safe='')}",
    )


@router.get("/trading/{mode}/drift/{name}/series")
def series(request: Request, mode: str, name: str) -> JSONResponse:
    dashboard, cache = _strategy(request, mode, name)
    return JSONResponse(series_of(dashboard, mode, name, cache))


@router.get("/parts/trading/{mode}/drift/{name}/values")
def values(request: Request, mode: str, name: str, page: int = 1) -> HTMLResponse:
    dashboard, cache = _strategy(request, mode, name)
    columns, rows, number, pages = values_table(dashboard, mode, name, page, cache)
    return dashboard.render(
        "parts/trading_equity.html",
        key=f"drift-{mode}",
        address=f"/parts/trading/{mode}/drift/{quote(name, safe='')}/values",
        columns=columns,
        rows=rows,
        number=number,
        pages=pages,
    )
