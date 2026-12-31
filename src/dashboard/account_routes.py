"""The trading page of each account, its kill switch page, and their commands (R24 to R29).

Every change goes through the ``ActionRunner``. Commands to a running trading
process are passed on by ``LiveClient``, which checks nothing itself: ``live.py``
does. A command is confirmed in a dialog first, which says what happens to
positions and orders. Only the kill switch has its dialog in the layout, so that
it opens without asking anybody.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import TYPE_CHECKING, Annotated
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN, ORPHAN_STRATEGY_NAME, SYMBOL_PATTERN
from src.core.definitions import DefinitionStore
from src.core.errors import ConfigurationError
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard import formatting
from src.dashboard.account_view import (
    account_page,
    blocked_reason,
    kill_page,
    number,
    portfolio_of,
    release_of,
    start_sentence,
    title_of,
)
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.live_start import live_start
from src.dashboard.settings import check_account
from src.dashboard.step_words import READ_ERRORS, database_of
from src.dashboard.store import read_drift, read_holdings


if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.responses import HTMLResponse

    from src.core.config import SystemConfig
    from src.core.drift import DriftAnswer
    from src.core.live_api import LiveState, StrategyStatus
    from src.dashboard.navigation import Page
    from src.dashboard.portfolio_file import PortfolioFile
    from src.dashboard.rendering import Dashboard
    from src.dashboard.trading_process import TradingProcess


__all__: list[str] = ["PAGES", "router"]

PAGES: tuple[Page, ...] = ()
"""The layout links the accounts, because their number is not known here."""

router = APIRouter()

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_STATUS = {"done": 200, "refused": 400, "failed": 500}
_DRIFT_COMMANDS = ("drift-keep", "drift-pause", "drift-change")
_MAX_NOTE = 2000
"""As long as ``live.py`` takes a note."""


def _dashboard(request: Request, mode: str) -> Dashboard:
    """The dashboard, if it has an account of *mode*."""
    dashboard: Dashboard = request.app.state.dashboard
    if mode not in dashboard.trading:
        raise HTTPException(404)
    return dashboard


# ── Pages ────────────────────────────────────────────────────────────────


@router.get("/trading/{mode}")
def trading_page(request: Request, mode: str) -> HTMLResponse:
    """The trading process of an account and its strategies."""
    dashboard = _dashboard(request, mode)
    page = account_page(dashboard, mode)
    return dashboard.page("account.html", f"/trading/{mode}", page=page, title=title_of(page.account))


@router.get("/parts/trading/{mode}")
def trading_part(request: Request, mode: str) -> HTMLResponse:
    """The page without its frame, for the refresh."""
    dashboard = _dashboard(request, mode)
    return dashboard.render("parts/account.html", page=account_page(dashboard, mode))


@router.get("/trading/{mode}/kill-switch")
def kill_switch_page(request: Request, mode: str) -> HTMLResponse:
    """What is still open after the kill switch, and how to trade again."""
    dashboard = _dashboard(request, mode)
    page = kill_page(dashboard, mode)
    return dashboard.page("kill_switch.html", f"/trading/{mode}", page=page, title=title_of(page.account))


@router.get("/parts/trading/{mode}/kill-switch")
def kill_switch_part(request: Request, mode: str) -> HTMLResponse:
    dashboard = _dashboard(request, mode)
    return dashboard.render("parts/kill_switch.html", page=kill_page(dashboard, mode))


# ── The kill switch ──────────────────────────────────────────────────────


@router.post("/trading/{mode}/kill-switch")
def trigger_kill_switch(request: Request, mode: str) -> JSONResponse:
    """Create the file that stops all. The action is recorded after it, so that no database is in the way (R25)."""
    dashboard = _dashboard(request, mode)
    outcome = dashboard.actions.run_first(
        request_info(request),
        "trading.kill_switch",
        mode,
        {},
        dashboard.trading[mode].trigger_kill_switch,
        confirmed=True,  # the dialog of the page is the confirmation
    )
    return JSONResponse({"status": outcome.status, "message": outcome.result}, _STATUS[outcome.status])


# ── Confirmation ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Ask:
    """What a dialog says before a command, and what its form sends."""

    title: str
    lines: list[str]
    button: str
    url: str
    values: dict[str, str]
    target: str
    quantity: str | None = None
    """The most that can be closed, if the dialog asks for a number of shares."""
    tick: bool = False
    """The operator must confirm that the cause of the errors is solved."""
    drift: bool = False
    """The dialog asks what follows if the strategy falls further than its backtest makes likely."""
    note: str | None = None
    """The label of a note field, if the dialog has one."""
    note_needed: bool = False


def _problem(text: str) -> ActionRefused:
    return ActionRefused(text)


def _name(text: str) -> str:
    if not NAME_PATTERN.fullmatch(text) or len(text) > NAME_MAX_LENGTH:
        msg = "That is not the name of a strategy."
        raise _problem(msg)
    return text


def _symbol(text: str) -> str:
    if not SYMBOL_PATTERN.fullmatch(text):
        msg = "That is not a symbol."
        raise _problem(msg)
    return text


def _decimal(text: str, what: str) -> Decimal:
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite():
        msg = f"{what} must be a number."
        raise _problem(msg)
    return value


def _weight(text: str) -> float:
    """A share of one from a number of percent."""
    percent = _decimal(text.removesuffix("%"), "The weight")
    if not 0 < percent <= 100:  # noqa: PLR2004 - percent
        msg = "The weight must be more than 0% and at most 100%."
        raise _problem(msg)
    return float(percent / 100)


def _price(text: str) -> Decimal:
    price = _decimal(text, "The price")
    if price < 0:
        msg = "The price cannot be below zero."
        raise _problem(msg)
    return price


def _pause_fall(text: str) -> float | None:
    """The optional fall in percent. ``None`` if the field was left empty."""
    text = text.strip()
    if not text:
        return None
    value = _decimal(text.removesuffix("%"), "The fall at which it pauses")
    if not 0 < value < 100:  # noqa: PLR2004 - percent
        msg = "The fall at which it pauses must be more than 0% and less than 100%."
        raise _problem(msg)
    return float(value)


def _prompt_number(text: str) -> int:
    if not (text.isascii() and text.isdigit() and len(text) < 16):  # noqa: PLR2004 - fits SQLite
        msg = "That is not the number of a question."
        raise _problem(msg)
    return int(text)


def _answer_of(text: str) -> DriftAnswer:
    if text == "keep":
        return "keep"
    if text == "pause":
        return "pause"
    if text == "change":
        return "change"
    msg = "That is not an answer."
    raise _problem(msg)


def _note(text: str) -> str:
    if len(text) > _MAX_NOTE:
        msg = f"The note is too long. Use at most {_MAX_NOTE} characters."
        raise _problem(msg)
    return text


def _quantity(text: str) -> float:
    value = float(_decimal(text, "The number of shares"))
    if not math.isfinite(value) or value <= 0:
        msg = "The number of shares must be more than zero."
        raise _problem(msg)
    return value


def _trade(text: str) -> int:
    if not (text.isascii() and text.isdigit() and len(text) < 16):  # noqa: PLR2004 - fits SQLite
        msg = "That is not the number of a trade."
        raise _problem(msg)
    return int(text)


def _start_share(text: str) -> float:
    """The share of the weight at the start, from a number of percent."""
    percent = _decimal(text.strip().removesuffix("%"), "The share at the start")
    if not 0 < percent <= 100:  # noqa: PLR2004 - percent
        msg = "The share at the start must be more than 0% and at most 100%."
        raise _problem(msg)
    return float(percent / 100)


def _matching(text: str) -> int:
    text = text.strip()
    if not (text.isascii() and text.isdigit() and len(text) < 7) or int(text) < 1:  # noqa: PLR2004 - digits
        msg = "Matching trades until the full weight is offered must be a whole number of at least 1."
        raise _problem(msg)
    return int(text)


def _account_config(dashboard: Dashboard, mode: str) -> SystemConfig:
    try:
        return check_account(dashboard.trading[mode].account.config_path)
    except ConfigurationError as exc:
        msg = f"The config of this account cannot be read. {exc}"
        raise _problem(msg) from exc


def _own_start(
    dashboard: Dashboard, mode: str, start_share: str, matching_trades: str
) -> tuple[float | None, int | None]:
    """What was chosen for this release alone. ``None`` where it is as in the config, so that a later change counts."""
    if not start_share.strip() and not matching_trades.strip():
        return None, None
    if mode != "live":
        msg = "Only the live account starts a strategy with a smaller size."
        raise _problem(msg)
    share = _start_share(start_share) if start_share.strip() else None
    trades = _matching(matching_trades) if matching_trades.strip() else None
    settings = _account_config(dashboard, mode).promotion
    return (
        None if share == settings.live_start_share else share,
        None if trades == settings.live_matching_trades else trades,
    )


def _live(process: TradingProcess) -> LiveState:
    view = process.look(fresh=True)
    if (reason := blocked_reason(view)) is not None or view.live is None:
        raise _problem(reason or "Atlas is not running.")
    return view.live


def _status(process: TradingProcess, name: str) -> StrategyStatus:
    found = next((status for status in _live(process).strategies if status.name == name), None)
    if found is None:
        msg = f"Atlas does not run a strategy {name}."
        raise _problem(msg)
    return found


def _held(status: StrategyStatus, symbol: str) -> str:
    held = next((position for position in status.positions if position.symbol == symbol), None)
    if held is None:
        msg = f"{status.name} holds no {symbol}."
        raise _problem(msg)
    return number(abs(Decimal(held.quantity)))


def _orders_words(dashboard: Dashboard, mode: str) -> str:
    """What the orderly stop does with orders, as the config of the account says."""
    try:
        config = check_account(dashboard.trading[mode].account.config_path)
    except ConfigurationError:
        return "Stops and targets stay at IBKR. Orders that have not filled may stay there too."
    if config.shutdown.leave_orders_on_exchange:
        return (
            "Stops and targets stay at IBKR. Orders that have not filled stay there too, "
            "so they may fill while Atlas is off."
        )
    return "Stops and targets stay at IBKR. Orders that would open a position and have not filled are cancelled."


def _ask(dashboard: Dashboard, mode: str, command: str, fields: dict[str, str]) -> _Ask:  # noqa: PLR0911, PLR0912 - one dialog for each command
    """The dialog of *command*. Raises ``ActionRefused`` if it cannot be asked."""
    process = dashboard.trading[mode]
    label = process.account.label
    real = ["This is the LIVE account. It trades real money."] if mode == "live" else []
    name = fields.get("name", "")
    url = f"/trading/{mode}/{command}"

    def ask(
        title: str,
        lines: list[str],
        button: str,
        values: dict[str, str],
        target: str,
        *,
        quantity: str | None = None,
        tick: bool = False,
    ) -> _Ask:
        return _Ask(title, [*real, *lines], button, url, values, target, quantity, tick)

    if command == "start":
        lines = [
            f"Atlas starts for the {label} account. Before any strategy runs, it compares orders and positions "
            "with IBKR. Then it trades at the next run. Stops and targets at IBKR stay as they are.",
        ]
        return ask("Start trading", lines, "Start trading", {}, "result-state")
    if command == "stop":
        lines = [
            _orders_words(dashboard, mode),
            "While Atlas is stopped, no closing rule runs and nothing new opens.",
        ]
        return ask("Stop trading", lines, "Stop trading", {}, "result-state")
    if command == "restart":
        lines = [
            "Atlas stops and starts again, which takes a minute or two. Changes of strategies, weights and "
            "releases count from then. A strategy whose weight or limits changed while it was not paused starts "
            "paused.",
            _orders_words(dashboard, mode),
        ]
        return ask("Apply the changes", lines, "Apply", {}, "result-state")
    if command == "pause":
        _name(name)
        lines = [
            f"{name} opens nothing more. Its orders that would open a position are cancelled.",
            "What it holds stays. Its stop-loss, target and closing rule go on.",
        ]
        return ask(f"Pause {name}", lines, "Pause", {"name": name}, f"result-s-{name}")
    if command == "resume":
        status = _status(process, _name(name))
        lines = ["It may open positions again at its next run."]
        if status.state in ("isolated", "disabled"):
            times = "1 time" if status.times_stopped == 1 else f"{status.times_stopped} times"
            lines = [
                f"It was stopped after errors, {times} so far. While it is stopped, its closing rule does not run. "
                "Stop-loss and target stay at IBKR.",
                f"The last error: {status.reason or 'not recorded'}",
                "Atlas builds it anew from its release. Start it again only if you know why it failed.",
            ]
        return ask(
            f"Resume {name}",
            lines,
            "Resume",
            {"name": name},
            f"result-s-{name}",
            tick=status.needs_confirmation,
        )
    if command in ("close", "reduce"):
        status = _status(process, _name(name))
        symbol = _symbol(fields.get("symbol", ""))
        held = _held(status, symbol)
        who = "no strategy" if name == ORPHAN_STRATEGY_NAME else name
        values = {"name": name, "symbol": symbol}
        if command == "close":
            lines = [
                f"Atlas cancels the orders on this position and sends one order that closes all {held} {symbol} "
                f"of {who}. Its stop-loss and target go with it.",
                "Outside trading hours the order waits for the next opening.",
            ]
            return ask(f"Close {symbol}", lines, "Close all", values, f"result-s-{name}")
        lines = [
            f"{who} holds {held} {symbol}. Atlas cancels the orders on this position, sends one order that closes "
            "the shares you name, and puts stop-loss and target back for what remains.",
            "Outside trading hours the order waits for the next opening.",
        ]
        return ask(f"Reduce {symbol}", lines, "Reduce", values, f"result-s-{name}", quantity=held)
    if command == "take-out":
        _name(name)
        lines = [
            f"{name} leaves the portfolio file. It holds nothing. Its release stays and can be added again.",
            "If Atlas runs, it stops running it at once.",
        ]
        values = {"name": name, "stamp": fields.get("stamp", "")}
        return ask(f"Take out {name}", lines, "Take out", values, "result-strategies")
    if command == "price":
        trade = _trade(fields.get("trade", ""))
        price = _price(fields.get("price", ""))
        found = next((t for t in read_holdings(process.account).unpriced if t.trade_id == trade), None)
        if found is None:
            msg = f"Trade {trade} does not wait for a price."
            raise _problem(msg)
        _live(process)
        lines = [
            f"Trade {trade} of {found.strategy_name} in {found.symbol} then counts with a price of {price} "
            f"{found.currency} instead of {number(found.estimate)}. The results that follow are worked out again.",
        ]
        return ask("Save the price", lines, "Save price", {"trade": str(trade), "price": str(price)}, "result-prices")
    if command == "add":
        return _ask_add(dashboard, mode, fields, ask)
    if command == "full-weight":
        return _ask_full_weight(dashboard, mode, fields, ask)
    raise HTTPException(404)


def _ask_full_weight(dashboard: Dashboard, mode: str, fields: dict[str, str], ask: Callable[..., _Ask]) -> _Ask:
    """The dialog before a live release trades its full weight (R81)."""
    if mode != "live":
        msg = "Only the live account starts a strategy with a smaller size."
        raise _problem(msg)
    account = dashboard.trading[mode].account
    name = _name(fields.get("name", ""))
    try:
        release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
        if release.release_id != fields.get("release_id", ""):
            msg = f"{name} has another release than the one that this page showed. Load the page again."
            raise _problem(msg)
        config = _account_config(dashboard, mode)
        start = live_start(account, config, release, dashboard.settings.own_database)
    except (ReleaseError, OSError, sqlite3.Error) as exc:
        msg = f"The release of {name} cannot be read: {exc}"
        raise _problem(msg) from exc
    if name not in config.capital.strategy_weights:
        msg = f"{name} is not in the portfolio."
        raise _problem(msg)
    if start.full:
        msg = f"{name} trades its full weight already."
        raise _problem(msg)
    if start.missing is not None:
        msg = f"{name} keeps its smaller size: {start.missing.removesuffix('.')}."
        raise _problem(msg)
    lines = [
        f"{name} now trades {formatting.percent(start.traded)} of the equity, a part of its weight. With the full "
        f"weight it trades {formatting.percent(start.weight)}.",
        f"{name} must be paused for this.",
        "It counts from the next start of Atlas. The strategy stays paused until you resume it.",
    ]
    values = {"name": name, "stamp": fields.get("stamp", ""), "release_id": release.release_id}
    return ask(f"Use the full weight of {name}", lines, "Use the full weight", values, f"result-s-{name}")


def _ask_drift(dashboard: Dashboard, mode: str, command: str, fields: dict[str, str]) -> _Ask:
    """The dialog that answers a prompt of the drift check."""
    process = dashboard.trading[mode]
    answer = _answer_of(command.removeprefix("drift-"))
    real = ["This is the LIVE account. It trades real money."] if mode == "live" else []
    name = _name(fields.get("name", ""))
    number_of = _prompt_number(fields.get("prompt_id", ""))
    found = read_drift(process.account)
    prompt = next((p for p in found.prompts if p.prompt_id == number_of and p.strategy_name == name), None)
    if prompt is None:
        msg = f"This question about {name} is no longer open. Load the page again."
        raise _problem(found.problem or msg)
    _live(process)
    values = {"name": name, "prompt_id": str(number_of), "answer": answer}
    note, needed = "Note (optional)", False
    if answer == "keep" and prompt.paused_by_check:
        title, button = f"Trade {name} again", "Trade again"
        lines = [f"{name} may open positions again at its next run. It is measured anew from then on."]
        note, needed = "Why does it keep trading?", True
    elif answer == "keep":
        title, button = f"Keep {name} trading", "Keep trading"
        lines = [f"{name} goes on as it is. Atlas asks again only if it gets worse, or once it has recovered."]
        note, needed = "Why does it keep trading?", True
    elif answer == "pause":
        title, button = f"Pause {name}", "Pause"
        lines = [
            f"{name} opens nothing more. Its orders that would open a position are cancelled.",
            "What it holds stays. Its stop-loss, target and closing rule go on.",
        ]
    else:
        title, button = f"Change {name}", "Change"
        lines = [
            "Your answer is saved, and this page then links to the builder with a copy of the strategy.",
            f"{name} stays paused."
            if prompt.paused_by_check
            else f"{name} goes on trading as it is until you pause it or start the new release.",
        ]
    url = f"/trading/{mode}/drift-answer"
    target = f"result-drift-{mode}"
    return _Ask(title, [*real, *lines], button, url, values, target, note=note, note_needed=needed)


def _ask_add(dashboard: Dashboard, mode: str, fields: dict[str, str], ask: Callable[..., _Ask]) -> _Ask:
    process = dashboard.trading[mode]
    name = _name(fields.get("name", ""))
    weight = _weight(fields.get("weight", ""))
    portfolio, problem = portfolio_of(dashboard, mode)
    if portfolio is None:
        raise _problem(problem or "There is no portfolio file.")
    release, why = release_of(ReleaseStore.for_mode(process.account.releases_db, process.account.mode), name)
    if release is None:
        raise _problem(why or f"There is no release {name}.")
    total = sum((Decimal(str(e.weight)) for e in portfolio.portfolio.strategies.values()), Decimal(str(weight)))
    lines = [
        f"{name} is added with a weight of {formatting.percent(weight)}. "
        f"The weights then add up to {formatting.percent(total)}.",
        "It trades from the next start of Atlas."
        if process.look().running is False
        else "It trades after the next restart. Press Apply afterwards.",
    ]
    values = {"name": name, "weight": fields.get("weight", ""), "stamp": fields.get("stamp", "")}
    if mode == "live":
        settings = _account_config(dashboard, mode).promotion
        share = fields.get("start_share", "")
        trades = fields.get("matching_trades", "")
        lines.insert(
            1,
            start_sentence(
                weight,
                _start_share(share) if share.strip() else settings.live_start_share,
                _matching(trades) if trades.strip() else settings.live_matching_trades,
                release.kind,
            ),
        )
        values |= {"start_share": share, "matching_trades": trades}
    return replace(ask(f"Add {name}", lines, "Add", values, "result-releases"), drift=True)


@router.get("/trading/{mode}/confirm/{command}")
def confirm(request: Request, mode: str, command: str) -> HTMLResponse:
    """The dialog before a command."""
    dashboard = _dashboard(request, mode)
    asking = _ask_drift if command in _DRIFT_COMMANDS else _ask
    try:
        asked = asking(dashboard, mode, command, dict(request.query_params))
    except ActionRefused as exc:
        return dashboard.render("parts/account_confirm.html", ask=None, title="Not possible", lines=[str(exc)])
    return dashboard.render("parts/account_confirm.html", ask=asked, title=asked.title, lines=asked.lines)


# ── Commands ─────────────────────────────────────────────────────────────


def _file(dashboard: Dashboard, mode: str) -> PortfolioFile:
    file = dashboard.portfolios.get(mode)
    if file is None:
        msg = "This account has no portfolio file."
        raise _problem(msg)
    return file


def _answer(
    request: Request,
    dashboard: Dashboard,
    action: str,
    target: str,
    details: dict[str, object],
    function: Callable[[], str],
    *,
    confirmed: str,
    link: Callable[[], tuple[str | None, str]] | None = None,
) -> Response:
    """Run the action and say beside the button how it went. *link* gives what to open after it succeeded."""
    outcome = dashboard.actions.run(
        request_info(request), action, target, details, function, confirmed=confirmed == "yes"
    )
    address, words = link() if link is not None and outcome.status == "done" else (None, "")
    response = dashboard.render(
        "parts/account_result.html",
        _STATUS[outcome.status],
        status=outcome.status,
        message=outcome.result,
        link=address,
        link_words=words,
    )
    response.headers["HX-Trigger"] = "trading-changed"
    return response


@router.post("/trading/{mode}/start")
def start(request: Request, mode: str, confirmed: Annotated[str, Form()] = "") -> Response:
    """Start ``live.py``."""
    dashboard = _dashboard(request, mode)
    process = dashboard.trading[mode]
    return _answer(request, dashboard, "trading.start", mode, {}, process.start, confirmed=confirmed)


@router.post("/trading/{mode}/stop")
def stop(request: Request, mode: str, confirmed: Annotated[str, Form()] = "") -> Response:
    """The orderly end of ``live.py``."""
    dashboard = _dashboard(request, mode)
    process = dashboard.trading[mode]
    return _answer(request, dashboard, "trading.stop", mode, {}, process.stop, confirmed=confirmed)


@router.post("/trading/{mode}/restart")
def restart(request: Request, mode: str, confirmed: Annotated[str, Form()] = "") -> Response:
    """Stop and start, so that changes of the files count."""
    dashboard = _dashboard(request, mode)
    process = dashboard.trading[mode]
    return _answer(request, dashboard, "trading.restart", mode, {}, process.restart, confirmed=confirmed)


@router.post("/trading/{mode}/pause")
def pause(
    request: Request, mode: str, name: Annotated[str, Form()] = "", confirmed: Annotated[str, Form()] = ""
) -> Response:
    dashboard = _dashboard(request, mode)

    def run() -> str:
        return dashboard.trading[mode].client.pause(_name(name))

    return _answer(request, dashboard, "trading.pause", f"{mode} {name}", {}, run, confirmed=confirmed)


@router.post("/trading/{mode}/resume")
def resume(
    request: Request,
    mode: str,
    name: Annotated[str, Form()] = "",
    cause_solved: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    dashboard = _dashboard(request, mode)
    solved = cause_solved == "yes"

    def run() -> str:
        return dashboard.trading[mode].client.resume(_name(name), cause_solved=solved)

    details: dict[str, object] = {"cause_solved": solved}
    return _answer(request, dashboard, "trading.resume", f"{mode} {name}", details, run, confirmed=confirmed)


@router.post("/trading/{mode}/close")
def close(
    request: Request,
    mode: str,
    name: Annotated[str, Form()] = "",
    symbol: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    dashboard = _dashboard(request, mode)

    def run() -> str:
        return dashboard.trading[mode].client.close_position(_name(name), _symbol(symbol))

    details: dict[str, object] = {"symbol": symbol}
    return _answer(request, dashboard, "trading.close", f"{mode} {name}", details, run, confirmed=confirmed)


@router.post("/trading/{mode}/reduce")
def reduce(
    request: Request,
    mode: str,
    name: Annotated[str, Form()] = "",
    symbol: Annotated[str, Form()] = "",
    quantity: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    dashboard = _dashboard(request, mode)

    def run() -> str:
        return dashboard.trading[mode].client.reduce_position(_name(name), _symbol(symbol), _quantity(quantity))

    details: dict[str, object] = {"symbol": symbol, "quantity": quantity}
    return _answer(request, dashboard, "trading.reduce", f"{mode} {name}", details, run, confirmed=confirmed)


@router.post("/trading/{mode}/price")
def enter_price(
    request: Request,
    mode: str,
    trade: Annotated[str, Form()] = "",
    price: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    dashboard = _dashboard(request, mode)

    def run() -> str:
        return dashboard.trading[mode].client.enter_price(_trade(trade), _price(price))

    details: dict[str, object] = {"trade": trade, "price": price}
    return _answer(request, dashboard, "trading.enter_price", mode, details, run, confirmed=confirmed)


@router.post("/trading/{mode}/add")
def add(  # noqa: PLR0913 - one argument for each field
    request: Request,
    mode: str,
    name: Annotated[str, Form()] = "",
    weight: Annotated[str, Form()] = "",
    stamp: Annotated[str, Form()] = "",
    drift_action: Annotated[str, Form()] = "alert",
    pause_at_fall_pct: Annotated[str, Form()] = "",
    start_share: Annotated[str, Form()] = "",
    matching_trades: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    dashboard = _dashboard(request, mode)

    def run(who: str) -> str:
        share, trades = _own_start(dashboard, mode, start_share, matching_trades)
        return _file(dashboard, mode).add(
            _name(name),
            _weight(weight),
            stamp,
            who,
            drift_action=drift_action,
            pause_at_fall_pct=_pause_fall(pause_at_fall_pct),
            start_share=share,
            matching_trades=trades,
        )

    details: dict[str, object] = {
        "weight": weight,
        "drift_action": drift_action,
        "pause_at_fall_pct": pause_at_fall_pct,
    }
    if start_share or matching_trades:
        details |= {"start_share": start_share, "matching_trades": matching_trades}
    return _answer(
        request,
        dashboard,
        "portfolio.add",
        f"{mode} {name}",
        details,
        partial(run, request_info(request).who),
        confirmed=confirmed,
    )


@router.post("/trading/{mode}/full-weight")
def full_weight(
    request: Request,
    mode: str,
    name: Annotated[str, Form()] = "",
    release_id: Annotated[str, Form()] = "",
    stamp: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    """Let a live release trade its full weight (R81). ``PortfolioFile`` decides whether it may."""
    dashboard = _dashboard(request, mode)
    process = dashboard.trading[mode]
    who = request_info(request).who

    def run() -> str:
        if mode != "live":
            msg = "Only the live account starts a strategy with a smaller size."
            raise _problem(msg)
        return _file(dashboard, mode).use_full_weight(
            _name(name),
            release_id,
            stamp,
            who,
            dashboard_db=dashboard.settings.own_database,
            not_paused=process.not_paused,
        )

    details: dict[str, object] = {"release_id": release_id}
    return _answer(request, dashboard, "portfolio.full_weight", f"{mode} {name}", details, run, confirmed=confirmed)


@router.post("/trading/{mode}/drift-answer")
def answer_drift(
    request: Request,
    mode: str,
    name: Annotated[str, Form()] = "",
    prompt_id: Annotated[str, Form()] = "",
    answer: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    """Pass the operator's decision on to ``live.py``, which saves it and acts on it."""
    dashboard = _dashboard(request, mode)

    def run() -> str:
        client = dashboard.trading[mode].client
        return client.answer_drift(_name(name), _prompt_number(prompt_id), _answer_of(answer), _note(note))

    link = partial(_copy_link, dashboard, mode, name) if answer == "change" else None
    details: dict[str, object] = {"prompt_id": prompt_id, "answer": answer, "note": note[:_MAX_NOTE]}
    return _answer(
        request,
        dashboard,
        "trading.drift_answer",
        f"{mode} {name}",
        details,
        run,
        confirmed=confirmed,
        link=link,
    )


def _copy_link(dashboard: Dashboard, mode: str, name: str) -> tuple[str | None, str]:
    """The builder with a copy of the strategy behind the release *name*, or why there is none."""
    release, why = release_of(ReleaseStore.for_mode(dashboard.trading[mode].account.releases_db, mode), name)
    if release is None:
        return None, f"No copy can be opened. {why}"
    try:
        built = DefinitionStore(database_of(dashboard)).get(release.strategy)
    except READ_ERRORS as exc:
        logger.warning("The strategy %s cannot be read: %s", release.strategy, exc, extra=_DOMAIN)
        return None, "No copy can be opened, because the research database cannot be read."
    if built is None:
        return None, (
            f"{release.strategy} has no version in the builder, for example because it is written as code. "
            "Change its file, then test and promote it again."
        )
    return f"/strategies/new?copy={quote(release.strategy, safe='')}", f"Open a copy of {release.strategy}"


@router.post("/trading/{mode}/take-out")
def take_out(
    request: Request,
    mode: str,
    name: Annotated[str, Form()] = "",
    stamp: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    dashboard = _dashboard(request, mode)

    def run(who: str) -> str:
        return dashboard.trading[mode].remove_strategy(_name(name), _file(dashboard, mode), stamp, who)

    return _answer(
        request,
        dashboard,
        "portfolio.remove",
        f"{mode} {name}",
        {},
        partial(run, request_info(request).who),
        confirmed=confirmed,
    )
