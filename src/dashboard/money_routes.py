"""The Risk and capital page and the Currency page of each account. Both only read."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from src.dashboard.currency_view import amounts_by_day, amounts_table, chart_currencies, currency_page, words_of
from src.dashboard.risk_view import risk_page, shares_by_day, shares_table


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse

    from src.dashboard.rendering import Dashboard
    from src.dashboard.risk_view import RiskPage
    from src.dashboard.settings import Account


__all__: list[str] = ["PAGES", "router"]

PAGES = ()
"""Reached from the pages of an account."""

router = APIRouter()


def _account(request: Request, mode: str) -> tuple[Dashboard, Account]:
    dashboard: Dashboard = request.app.state.dashboard
    if mode not in dashboard.trading:
        raise HTTPException(404)
    return dashboard, dashboard.trading[mode].account


def _risk(dashboard: Dashboard, mode: str) -> RiskPage:
    process = dashboard.trading[mode]
    return risk_page(process.account, process.look(), dashboard.setting("currency", "GBP"))


@router.get("/trading/{mode}/risk")
def risk(request: Request, mode: str) -> HTMLResponse:
    dashboard, account = _account(request, mode)
    title = f"Risk and capital, {account.label.capitalize()}"
    return dashboard.page("risk.html", f"/trading/{mode}", title=title, page=_risk(dashboard, mode))


@router.get("/parts/trading/{mode}/risk")
def risk_part(request: Request, mode: str) -> HTMLResponse:
    dashboard, _ = _account(request, mode)
    return dashboard.render("parts/risk.html", page=_risk(dashboard, mode))


@router.get("/trading/{mode}/risk/shares")
def shares(request: Request, mode: str) -> JSONResponse:
    dashboard, account = _account(request, mode)
    return JSONResponse(shares_by_day(account, dashboard.setting("currency", "GBP")))


@router.get("/parts/trading/{mode}/risk/table")
def shares_part(request: Request, mode: str, page: int = 1) -> HTMLResponse:
    dashboard, account = _account(request, mode)
    columns, rows, number, pages = shares_table(account, dashboard.setting("currency", "GBP"), page)
    return dashboard.render(
        "parts/trading_equity.html",
        key=f"shares-{mode}",
        address=f"/parts/trading/{mode}/risk/table",
        columns=columns,
        rows=rows,
        number=number,
        pages=pages,
    )


@router.get("/trading/{mode}/currency")
def currency(request: Request, mode: str) -> HTMLResponse:
    dashboard, account = _account(request, mode)
    charts = [(code, words_of(code)) for code in chart_currencies(account)]
    return dashboard.page(
        "currency.html",
        f"/trading/{mode}",
        title=f"Currency, {account.label.capitalize()}",
        page=currency_page(dashboard, mode),
        charts=charts,
    )


@router.get("/parts/trading/{mode}/currency")
def currency_part(request: Request, mode: str) -> HTMLResponse:
    dashboard, _ = _account(request, mode)
    return dashboard.render("parts/currency.html", page=currency_page(dashboard, mode))


def _known_currency(account: Account, code: str) -> None:
    if code not in chart_currencies(account):
        raise HTTPException(404)


@router.get("/trading/{mode}/currency/{code}/series")
def series(request: Request, mode: str, code: str) -> JSONResponse:
    _, account = _account(request, mode)
    _known_currency(account, code)
    return JSONResponse(amounts_by_day(account, code))


@router.get("/parts/trading/{mode}/currency/{code}/table")
def series_part(request: Request, mode: str, code: str, page: int = 1) -> HTMLResponse:
    dashboard, account = _account(request, mode)
    _known_currency(account, code)
    columns, rows, number, pages = amounts_table(account, code, page)
    return dashboard.render(
        "parts/trading_equity.html",
        key=f"currency-{mode}-{code}",
        address=f"/parts/trading/{mode}/currency/{code}/table",
        columns=columns,
        rows=rows,
        number=number,
        pages=pages,
    )
