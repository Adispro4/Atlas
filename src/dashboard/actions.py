"""The single door for every change that is asked for in the dashboard (R43).

An action is recorded before it runs and again when it has ended. A later login
only has to change ``current_user`` and check what ``ActionRunner.run`` is given.
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from starlette.requests import Request

    from src.dashboard.own_db import OwnDatabase


__all__: list[str] = [
    "ACTIONS",
    "Action",
    "ActionFailed",
    "ActionOutcome",
    "ActionRefused",
    "ActionRunner",
    "RequestInfo",
    "current_user",
    "request_info",
    "set_currency",
    "set_theme",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

CURRENCIES: tuple[str, ...] = ("GBP", "USD")
THEMES: tuple[str, ...] = ("system", "light", "dark")


@dataclass(frozen=True)
class Action:
    """What the dashboard can be asked to do."""

    name: str
    description: str
    needs_confirmation: bool


ACTIONS: dict[str, Action] = {
    action.name: action
    for action in (
        Action("display.currency", "Show money in GBP or USD.", needs_confirmation=False),
        Action("system.clean_up", "Delete old logs, run folders and backups.", needs_confirmation=True),
        Action("system.clean_up_ages", "Change from which age files count as old.", needs_confirmation=False),
        Action("display.theme", "Show the pages light, dark, or as the computer is set.", needs_confirmation=False),
        Action("data.import", "Import a price file.", needs_confirmation=False),
        Action("jobs.start", "Start a piece of research work.", needs_confirmation=False),
        Action("comparison.start", "Compare a strategy with its backtest.", needs_confirmation=False),
        Action("incidents.note", "Keep a note beside a finding of an incident report.", needs_confirmation=False),
        Action("incidents.solve", "Mark a finding of an incident report as solved.", needs_confirmation=False),
        Action("incidents.report", "Make the incident reports now.", needs_confirmation=False),
        Action("jobs.stop", "Stop a run, or take it out of the queue.", needs_confirmation=False),
        Action("jobs.kill", "End a run at once that did not stop.", needs_confirmation=True),
        Action("jobs.front", "Move a run to the front of the queue.", needs_confirmation=False),
        Action(
            "research.unseen",
            "Queue work that shows the days that were kept aside for the check on unseen data.",
            needs_confirmation=True,
        ),
        Action("references.add", "Keep a backtest as a reference run.", needs_confirmation=False),
        Action("references.remove", "Take a backtest out of the reference runs.", needs_confirmation=False),
        Action("references.check", "Queue a check of every reference run.", needs_confirmation=True),
        Action("strategies.save", "Save a version of a built strategy.", needs_confirmation=False),
        Action("strategies.delete", "Delete a built strategy.", needs_confirmation=True),
        Action("strategies.set_aside", "Set a version of a strategy aside, with the reason.", needs_confirmation=True),
        Action("strategies.take_back", "Undo setting a strategy aside.", needs_confirmation=False),
        Action("trading.start", "Start the trading process of an account.", needs_confirmation=True),
        Action("trading.stop", "Stop trading. Stops and targets stay at IBKR.", needs_confirmation=True),
        Action("trading.restart", "Stop and start trading, so that changes count.", needs_confirmation=True),
        Action(
            "trading.kill_switch", "Cancel all orders and close all positions of an account.", needs_confirmation=True
        ),
        Action("trading.pause", "Let a strategy open nothing.", needs_confirmation=True),
        Action("trading.drift_answer", "Answer a question of the drift check.", needs_confirmation=True),
        Action("trading.resume", "Let a strategy trade again.", needs_confirmation=True),
        Action("trading.close", "Close a position.", needs_confirmation=True),
        Action("trading.reduce", "Close a part of a position.", needs_confirmation=True),
        Action("trading.enter_price", "Enter the price of a trade that IBKR did not report.", needs_confirmation=False),
        Action("portfolio.add", "Put a release into the portfolio of an account.", needs_confirmation=True),
        Action("portfolio.full_weight", "Let a live strategy trade its full weight.", needs_confirmation=True),
        Action("portfolio.remove", "Take a release out of the portfolio of an account.", needs_confirmation=True),
        Action("portfolio.change", "Change weights, limits and alerts of an account.", needs_confirmation=True),
        Action("portfolio.undo", "Take back the last change of weights, limits and alerts.", needs_confirmation=True),
        Action("releases.promote", "Make a tested strategy a release for paper trading.", needs_confirmation=True),
        Action("releases.go_live", "Let a release tested on paper trade real money.", needs_confirmation=True),
        Action("releases.retire", "Take a release out of use.", needs_confirmation=True),
        Action("releases.recheck", "Repeat the backtests of releases with today's code.", needs_confirmation=False),
        Action("strategies.wish", "Save what the builder cannot express yet.", needs_confirmation=False),
        Action("strategies.wish_done", "Mark a wish as done.", needs_confirmation=False),
    )
}


class ActionRefused(Exception):  # noqa: N818 - it is an answer, not an error of the program
    """The action is not carried out. The message says why, in plain English."""


class ActionFailed(Exception):  # noqa: N818 - as above
    """The action went wrong, or nobody knows whether it was carried out. The message says so, in plain English."""


@dataclass(frozen=True)
class RequestInfo:
    """Who asks, and from where."""

    who: str
    from_address: str


@dataclass(frozen=True)
class ActionOutcome:
    """How an action ended. ``status`` is ``done``, ``failed`` or ``refused``."""

    action_id: int | None
    """``None`` if it could not be recorded."""
    status: str
    result: str


def current_user(request: Request) -> str:  # noqa: ARG001 - a login will read it from the request
    """Who makes the request. There is no login yet, and only this PC can reach the dashboard."""
    return "operator"


def request_info(request: Request) -> RequestInfo:
    """Who asks and from where, for the record."""
    address = request.client.host if request.client is not None else "unknown"
    return RequestInfo(who=current_user(request), from_address=address)


class ActionRunner:
    """Runs actions and records each one."""

    def __init__(self, database: OwnDatabase, registry: Mapping[str, Action] = ACTIONS) -> None:
        self._database = database
        self._registry = registry

    def run(
        self,
        who: RequestInfo,
        name: str,
        target: str,
        details: Mapping[str, object],
        function: Callable[[], str],
        *,
        confirmed: bool = False,
    ) -> ActionOutcome:
        """Record the action, run *function*, and record how it ended.

        *function* returns a sentence about the result, and raises ``ActionRefused``
        if it must not be done. If the action cannot be recorded, it is not run.
        """
        return self.run_numbered(who, name, target, details, lambda _action_id: function(), confirmed=confirmed)

    def run_numbered(
        self,
        who: RequestInfo,
        name: str,
        target: str,
        details: Mapping[str, object],
        function: Callable[[int], str],
        *,
        confirmed: bool = False,
    ) -> ActionOutcome:
        """As ``run``, for a *function* that keeps the number of the action beside what it makes."""
        action_id = self._database.start_action(
            who=who.who, from_address=who.from_address, action=name, target=target, details=details
        )
        status, result = self._carry_out(name, partial(function, action_id), confirmed=confirmed)
        self._database.finish_action(action_id, status, result)
        return ActionOutcome(action_id, status, result)

    def run_first(
        self,
        who: RequestInfo,
        name: str,
        target: str,
        details: Mapping[str, object],
        function: Callable[[], str],
        *,
        confirmed: bool = False,
    ) -> ActionOutcome:
        """Run *function* at once and record it after that, for the kill switch.

        A database that is full or locked must not keep anybody from closing all positions.
        """
        status, result = self._carry_out(name, function, confirmed=confirmed)
        try:
            action_id = self._database.record_action(
                who=who.who,
                from_address=who.from_address,
                action=name,
                target=target,
                details=details,
                status=status,
                result=result,
            )
        except sqlite3.Error:
            logger.exception("Action %s was not recorded: %s (%s)", name, status, result, extra=_DOMAIN)
            return ActionOutcome(None, status, result)
        return ActionOutcome(action_id, status, result)

    def _carry_out(self, name: str, function: Callable[[], str], *, confirmed: bool) -> tuple[str, str]:
        action = self._registry.get(name)
        if action is None:
            return "refused", f"There is no action '{name}'."
        if action.needs_confirmation and not confirmed:
            return "refused", "This action needs to be confirmed."
        try:
            return "done", function()
        except ActionRefused as exc:
            return "refused", str(exc)
        except ActionFailed as exc:
            logger.warning("Action %s failed: %s", name, exc, exc_info=exc.__cause__, extra=_DOMAIN)
            return "failed", str(exc)
        except Exception:
            reference = secrets.token_hex(4)
            logger.exception("Action %s failed (reference %s)", name, reference, extra=_DOMAIN)
            return "failed", f"Something went wrong (reference {reference}). The log has the details."


def set_currency(database: OwnDatabase, value: str) -> str:
    """Change the currency of the display. Stored amounts, limits and sizes stay as they are."""
    if value not in CURRENCIES:
        msg = "The currency is GBP or USD."
        raise ActionRefused(msg)
    database.set_setting("currency", value)
    return f"Money is shown in {value}."


def set_theme(database: OwnDatabase, value: str) -> str:
    """Change between the light and the dark look."""
    if value not in THEMES:
        msg = "The theme is system, light or dark."
        raise ActionRefused(msg)
    database.set_setting("theme", value)
    return f"The theme is {value}."
