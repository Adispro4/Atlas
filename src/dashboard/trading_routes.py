"""The Overview page and the parts that refresh themselves."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request

from src.dashboard.account_view import blocked_reason
from src.dashboard.backtest_shared import day_words
from src.dashboard.navigation import Page, Section
from src.dashboard.store import AccountSnapshot, DriftPrompt, read_account, read_drift
from src.dashboard.trading_process import ProcessState


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse

    from src.dashboard.rendering import AccountStatus, Dashboard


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


def _card(entry: AccountStatus, currency: str) -> _Card:
    snapshot = read_account(entry.account, currency)
    drift = read_drift(entry.account)
    questions = [
        _Question(prompt, day_words(prompt.session_date), _LEVEL_WORDS.get(prompt.level, _LEVEL_WORDS[2]))
        for prompt in drift.prompts
    ]
    # What the snapshot says about the same file already is not said twice.
    problem = drift.problem if drift.problem not in snapshot.problems else None
    return _Card(entry, snapshot, questions, problem, blocked_reason(entry.view))


def _cards(dashboard: Dashboard) -> list[_Card]:
    currency = _currency(dashboard)
    return [_card(entry, currency) for entry in dashboard.statuses()]


@router.get("/")
def overview(request: Request) -> HTMLResponse:
    """One card for each account."""
    dashboard: Dashboard = request.app.state.dashboard
    return dashboard.page("overview.html", "/", cards=_cards(dashboard))


@router.get("/parts/overview")
def overview_part(request: Request) -> HTMLResponse:
    """The cards alone, for the refresh."""
    dashboard: Dashboard = request.app.state.dashboard
    return dashboard.render("parts/overview.html", cards=_cards(dashboard), currency=_currency(dashboard))


@router.get("/parts/status")
def status_part(request: Request) -> HTMLResponse:
    """The states of the accounts in the top bar."""
    dashboard: Dashboard = request.app.state.dashboard
    return dashboard.render("parts/status.html", statuses=dashboard.statuses(), instance=dashboard.instance)
