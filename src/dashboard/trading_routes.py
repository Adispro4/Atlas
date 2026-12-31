"""The Overview page, its curves and the parts that refresh themselves."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from src.dashboard.account_view import blocked_reason
from src.dashboard.backtest_shared import day_words
from src.dashboard.comparison_view import open_differences
from src.dashboard.incident_view import open_words
from src.dashboard.navigation import Page, Section
from src.dashboard.overview_view import account_curves, account_figures, account_money, equity_table
from src.dashboard.store import AccountSnapshot, DriftPrompt, read_account, read_drift
from src.dashboard.trading_process import ProcessState


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse

    from src.dashboard.overview_view import AccountFigures, AccountMoney
    from src.dashboard.rendering import AccountStatus, Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["PAGES", "router"]

PAGES: tuple[Page, ...] = (Page("Overview", "/", Section.TRADING),)

router = APIRouter()

_LEVEL_WORDS = {1: "Look at it when you can", 2: "Look at it soon"}


@dataclass(frozen=True)
class _Question:
    """A prompt of the drift check, in the words of the page."""

    prompt: DriftPrompt
    day: str
    level: str


@dataclass(frozen=True)
class _Card:
    """One account on the Overview."""

    entry: AccountStatus
    snapshot: AccountSnapshot
    questions: list[_Question]
    question_problem: str | None
    """Why it is not known whether the drift check asks something."""
    blocked: str | None
    """Why nothing can be answered now."""
    figures: AccountFigures
    differences: list[str]
    """Strategies that differ from their backtest, a sentence each."""
    incidents: str | None
    """How many incidents are open, ``None`` if none."""

    @property
    def current(self) -> bool:
        """Whether the stored figures are those of a process that runs now."""
        return self.entry.view.state in (ProcessState.RUNNING, ProcessState.NO_CONNECTION)

    @property
    def halted(self) -> bool:
        return self.entry.view.state in (ProcessState.HALTED, ProcessState.CLOSING)


def _currency(dashboard: Dashboard) -> str:
    """The currency of the switch."""
    return dashboard.setting("currency", "GBP")


def _card(dashboard: Dashboard, entry: AccountStatus, currency: str) -> _Card:
    snapshot = read_account(entry.account, currency)
    drift = read_drift(entry.account)
    questions = [
        _Question(prompt, day_words(prompt.session_date), _LEVEL_WORDS.get(prompt.level, _LEVEL_WORDS[2]))
        for prompt in drift.prompts
    ]
    # What the snapshot says about the same file already is not said twice.
    problem = drift.problem if drift.problem not in snapshot.problems else None
    current = entry.view.state in (ProcessState.RUNNING, ProcessState.NO_CONNECTION)
    found = account_figures(entry.account, currency, current=current)
    # What the card says already is not said twice.
    said = {*snapshot.problems, drift.problem}
    found = replace(found, problems=tuple(text for text in found.problems if text not in said))
    differences = open_differences(dashboard, entry.account)
    incidents = open_words(dashboard.database, entry.account.mode)
    return _Card(entry, snapshot, questions, problem, blocked_reason(entry.view), found, differences, incidents)


def _cards(dashboard: Dashboard, mode: str | None = None) -> list[_Card]:
    """One for each account, or only the one of *mode*."""
    currency = _currency(dashboard)
    entries = [entry for entry in dashboard.statuses() if mode in (None, entry.account.mode)]
    if mode is not None and not entries:
        raise HTTPException(404)
    return [_card(dashboard, entry, currency) for entry in entries]


def _account(dashboard: Dashboard, mode: str) -> Account:
    if mode not in dashboard.trading:
        raise HTTPException(404)
    return dashboard.trading[mode].account


def _money(dashboard: Dashboard, entry: AccountStatus) -> AccountMoney:
    current = entry.view.state in (ProcessState.RUNNING, ProcessState.NO_CONNECTION)
    return account_money(entry.account, _currency(dashboard), current=current)


@router.get("/")
def overview(request: Request) -> HTMLResponse:
    """A column for each account: its state and figures, its curves, its capital and positions."""
    dashboard: Dashboard = request.app.state.dashboard
    cards = _cards(dashboard)
    amounts = {card.entry.account.mode: _money(dashboard, card.entry) for card in cards}
    return dashboard.page("overview.html", "/", cards=cards, amounts=amounts)


@router.get("/parts/overview")
def overview_part(request: Request, mode: str | None = None) -> HTMLResponse:
    """The state, the figures and the signals, for the refresh. The curves stay outside of it."""
    dashboard: Dashboard = request.app.state.dashboard
    return dashboard.render("parts/overview.html", cards=_cards(dashboard, mode), currency=_currency(dashboard))


@router.get("/parts/overview/money")
def overview_money_part(request: Request, mode: str) -> HTMLResponse:
    """The capital and the positions of an account, for the refresh."""
    dashboard: Dashboard = request.app.state.dashboard
    _account(dashboard, mode)
    entry = next(found for found in dashboard.statuses() if found.account.mode == mode)
    return dashboard.render("parts/overview_money.html", account=entry.account, money=_money(dashboard, entry))


@router.get("/trading/{mode}/curves")
def curves(request: Request, mode: str) -> JSONResponse:
    """The equity curves in the currency of the switch, and which strategies hold something."""
    dashboard: Dashboard = request.app.state.dashboard
    return JSONResponse(account_curves(_account(dashboard, mode), _currency(dashboard)))


@router.get("/parts/trading/{mode}/equity")
def equity_part(request: Request, mode: str, page: int = 1) -> HTMLResponse:
    """The values of the curves as a table."""
    dashboard: Dashboard = request.app.state.dashboard
    columns, rows, number, pages = equity_table(_account(dashboard, mode), _currency(dashboard), page)
    return dashboard.render(
        "parts/trading_equity.html",
        key=mode,
        address=f"/parts/trading/{mode}/equity",
        columns=columns,
        rows=rows,
        number=number,
        pages=pages,
    )


@router.get("/parts/status")
def status_part(request: Request) -> HTMLResponse:
    """The states of the accounts in the top bar."""
    dashboard: Dashboard = request.app.state.dashboard
    return dashboard.render("parts/status.html", statuses=dashboard.statuses(), instance=dashboard.instance)
