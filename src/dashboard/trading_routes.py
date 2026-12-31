"""The Overview page and the parts that refresh themselves."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request

from src.dashboard.navigation import Page, Section
from src.dashboard.store import AccountSnapshot, RunState, read_account


if TYPE_CHECKING:
    from starlette.responses import HTMLResponse

    from src.dashboard.rendering import AccountStatus, Dashboard


__all__: list[str] = ["PAGES", "router"]

PAGES: tuple[Page, ...] = (Page("Overview", "/", Section.TRADING),)

router = APIRouter()


@dataclass(frozen=True)
class _Card:
    """One account on the Overview."""

    entry: AccountStatus
    snapshot: AccountSnapshot

    @property
    def current(self) -> bool:
        """Whether the stored figures are those of a process that runs now."""
        return self.entry.status.state is RunState.RUNNING


def _currency(dashboard: Dashboard) -> str:
    """The currency of the switch."""
    return dashboard.database.get_setting("currency") or "GBP"


def _cards(dashboard: Dashboard) -> list[_Card]:
    currency = _currency(dashboard)
    return [_Card(entry, read_account(entry.account, currency)) for entry in dashboard.statuses()]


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
