"""The page of one strategy of an account, with its curve, price chart, trades and signals."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from src.dashboard.strategy_view import (
    bars_of,
    chart_symbols,
    curves_of,
    equity_table_of,
    known_strategy,
    signals_of,
    stored_bars,
    strategy_page,
    trades_of,
)


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["PAGES", "router"]

PAGES = ()
"""Reached from the page of the account."""

router = APIRouter()


def _known(request: Request, mode: str, name: str) -> tuple[Dashboard, Account]:
    """404 for an account or a strategy that nothing knows."""
    dashboard: Dashboard = request.app.state.dashboard
    if mode not in dashboard.trading or not known_strategy(dashboard, mode, name):
        raise HTTPException(404)
    return dashboard, dashboard.trading[mode].account


def _address(mode: str, name: str) -> str:
    return f"/trading/{mode}/strategy/{quote(name, safe='')}"


def _chart_context(dashboard: Dashboard, mode: str, name: str, symbol: str) -> dict[str, object]:
    _, problem = stored_bars(dashboard, symbol)
    return {"address": _address(mode, name), "chart_symbol": symbol, "chart_problem": problem}


@router.get("/trading/{mode}/strategy/{name}")
def page(request: Request, mode: str, name: str) -> HTMLResponse:
    dashboard, account = _known(request, mode, name)
    found = strategy_page(dashboard, mode, name)
    release_symbols = [] if found.entry.release is None else list(found.entry.release.symbols)
    symbols = chart_symbols(dashboard, account, name, release_symbols)
    rows, number, pages, trade_problem = trades_of(dashboard, account, name, 1)
    signals, signal_problem = signals_of(account, name)
    chart = _chart_context(dashboard, mode, name, symbols[0]) if symbols else {}
    return dashboard.page(
        "trading_strategy.html",
        f"/trading/{mode}",
        page=found,
        address=_address(mode, name),
        chart_symbols=symbols,
        chart_symbol=chart.get("chart_symbol"),
        chart_problem=chart.get("chart_problem"),
        trades=rows,
        trade_number=number,
        trade_pages=pages,
        signals=signals,
        problems=[text for text in (trade_problem, signal_problem) if text],
    )


@router.get("/parts/trading/{mode}/strategy/{name}")
def live_part(request: Request, mode: str, name: str) -> HTMLResponse:
    """State, figures, positions and the drift check, for the refresh."""
    dashboard, _ = _known(request, mode, name)
    return dashboard.render(
        "parts/trading_strategy.html",
        page=strategy_page(dashboard, mode, name),
        address=_address(mode, name),
    )


@router.get("/trading/{mode}/strategy/{name}/curves")
def curves(request: Request, mode: str, name: str) -> JSONResponse:
    dashboard, account = _known(request, mode, name)
    return JSONResponse(curves_of(dashboard, account, name))


@router.get("/parts/trading/{mode}/strategy/{name}/equity")
def equity_part(request: Request, mode: str, name: str, page: int = 1) -> HTMLResponse:
    dashboard, account = _known(request, mode, name)
    columns, rows, number, pages = equity_table_of(dashboard, account, name, page)
    return dashboard.render(
        "parts/trading_equity.html",
        key=mode,
        address=f"/parts/trading/{mode}/strategy/{quote(name, safe='')}/equity",
        columns=columns,
        rows=rows,
        number=number,
        pages=pages,
    )


@router.get("/parts/trading/{mode}/strategy/{name}/trades")
def trades_part(request: Request, mode: str, name: str, page: int = 1) -> HTMLResponse:
    dashboard, account = _known(request, mode, name)
    rows, number, pages, problem = trades_of(dashboard, account, name, page)
    return dashboard.render(
        "parts/trading_trades.html",
        address=_address(mode, name),
        trades=rows,
        trade_number=number,
        trade_pages=pages,
        problems=[problem] if problem else [],
    )


@router.get("/parts/trading/{mode}/strategy/{name}/chart")
def chart_part(request: Request, mode: str, name: str, symbol: str = "") -> HTMLResponse:
    dashboard, account = _known(request, mode, name)
    if symbol not in chart_symbols(dashboard, account, name, _release_symbols(dashboard, mode, name)):
        raise HTTPException(404)
    context = _chart_context(dashboard, mode, name, symbol)
    return dashboard.render(
        "parts/trading_price.html",
        address=context["address"],
        chart_symbol=context["chart_symbol"],
        chart_problem=context["chart_problem"],
    )


@router.get("/trading/{mode}/strategy/{name}/bars")
def bars(request: Request, mode: str, name: str, symbol: str = "") -> Response:
    dashboard, account = _known(request, mode, name)
    if symbol not in chart_symbols(dashboard, account, name, _release_symbols(dashboard, mode, name)):
        raise HTTPException(404)
    found = bars_of(dashboard, account, name, symbol)
    if isinstance(found, str):
        return JSONResponse({"error": found}, status_code=422)
    return JSONResponse(found)


def _release_symbols(dashboard: Dashboard, mode: str, name: str) -> list[str]:
    release = strategy_page(dashboard, mode, name).entry.release
    return [] if release is None else list(release.symbols)
