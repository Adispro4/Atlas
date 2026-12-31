"""Templates, and what every page is given."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import HTMLResponse

from src.core.markets import US
from src.dashboard import formatting
from src.dashboard.store import account_state


if TYPE_CHECKING:
    from markupsafe import Markup

    from src.dashboard.actions import ActionRunner
    from src.dashboard.navigation import Navigation
    from src.dashboard.own_db import OwnDatabase
    from src.dashboard.settings import Account, Settings
    from src.dashboard.store import AccountState


__all__: list[str] = ["AccountStatus", "Dashboard"]

_TEMPLATES = Path(__file__).resolve().parent / "templates"


@dataclass(frozen=True)
class AccountStatus:
    """An account with its state, as the top bar shows it."""

    account: Account
    status: AccountState


class Dashboard:
    """What the routes need, one for each running dashboard."""

    def __init__(
        self,
        *,
        settings: Settings,
        database: OwnDatabase,
        actions: ActionRunner,
        navigation: Navigation,
        token: str,
        instance: str,
        version: str | None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.actions = actions
        self.navigation = navigation
        self.token = token
        self.instance = instance
        self.version = version
        self.started_at = datetime.now(UTC)
        self.templates = Environment(loader=FileSystemLoader(_TEMPLATES), autoescape=True, undefined=StrictUndefined)
        self.templates.filters.update(
            local_time=self._local_time,
            day_names=formatting.day_names,
            age=formatting.age_in_words,
            money=formatting.money,
            percent=formatting.percent,
            file_size=formatting.file_size,
            mask_account=formatting.mask_account,
        )
        self.templates.globals.update(asset_version=instance)

    def _local_time(self, value: datetime | str | None, symbol: str | None = None) -> Markup | str:
        """Adam's time, and on hover that of the exchange of *symbol*, or of New York without one."""
        market = self.settings.research.execution.market_of(symbol) if symbol else US
        return formatting.local_time(value, self.settings.time_zone, market)

    def statuses(self) -> list[AccountStatus]:
        """The state of every account at this moment."""
        return [AccountStatus(account, account_state(account)) for account in self.settings.accounts]

    def render(self, template: str, status_code: int = 200, **context: object) -> HTMLResponse:
        """A template by itself, for a part of a page."""
        html = self.templates.get_template(template).render(context)
        return HTMLResponse(html, status_code=status_code)

    def page(self, template: str, path: str, status_code: int = 200, **context: object) -> HTMLResponse:
        """A page in the layout, with the navigation, the top bar and the token."""
        return self.render(
            template,
            status_code,
            bare=False,
            path=path,
            sections=self.navigation.sections(),
            statuses=self.statuses(),
            currency=self.database.get_setting("currency") or "GBP",
            theme=self.database.get_setting("theme") or "system",
            token=self.token,
            instance=self.instance,
            **context,
        )

    def error_page(self, status_code: int, title: str, message: str) -> HTMLResponse:
        """An error in the layout, without the token and without anything about the accounts.

        It is also the answer to requests that were refused, so it must give nothing away,
        and it reads no file, so that it works when something else is broken.
        """
        return self.render(
            "error.html",
            status_code,
            bare=True,
            path="",
            sections=self.navigation.sections(),
            theme="system",
            title=title,
            message=message,
        )
