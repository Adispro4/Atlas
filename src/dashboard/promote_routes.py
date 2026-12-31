"""The Promote page, and what is done with releases: recheck and retire (R15 to R18, R22).

The dashboard judges nothing. What may be promoted comes from
``research.py promote --dry-run``, and which releases would open nothing from
``research.py recheck --dry-run``. Promotion and recheck take as long as a
backtest, so they are jobs of the queue. Retiring takes a moment and runs at once.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from anyio import from_thread
from fastapi import APIRouter, Form, Request
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import Response

from src.core import backtest_results as data
from src.core.const import NAME_PATTERN
from src.core.errors import ConfigurationError
from src.core.releases import ReleaseError, ReleaseStore, what_is_open
from src.dashboard import formatting
from src.dashboard.account_view import default_weight, portfolio_of
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.backtest_routes import beside_holding
from src.dashboard.backtest_shared import backtest_store, currency_of, day_words, figure_lines, period_words
from src.dashboard.jobs import INPUT_PLACEHOLDER, RELEASE_PROMOTE, RELEASE_RECHECK
from src.dashboard.preview_routes import short_research
from src.dashboard.security import error_response
from src.dashboard.settings import check_account
from src.dashboard.step_words import READ_ERRORS, database_of
from src.dashboard.strategy_path import state_of_files


if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.responses import HTMLResponse

    from src.core.releases import Level
    from src.dashboard.jobs import JobQueue
    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = [
    "PAGES",
    "account_of",
    "accounts_listing",
    "not_twice",
    "one_line",
    "queue_job",
    "refuse",
    "released",
    "router",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES: tuple[Page, ...] = ()
"""The Promote page is reached from a run, a check and the steps of a strategy."""

router = APIRouter()

_RUN_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
_MAX_NAME = 200
"""Longer text is not passed to the command. The command decides what a name may be."""
_MAX_TEXT = 500
_WHAT = "preview of the promotion"
_WAIT_SECONDS = 60.0
_RETRY_SECONDS = 0.5


def _dashboard(request: Request) -> Dashboard:
    result: Dashboard = request.app.state.dashboard
    return result


def _config_option(dashboard: Dashboard) -> str:
    return f"--config={dashboard.settings.research_config_path}"


def account_of(dashboard: Dashboard, mode: str) -> Account | None:
    """The account of ``dashboard.yaml`` with this mode. ``None`` if there is none."""
    return next((account for account in dashboard.settings.accounts if account.mode == mode), None)


def _releases(dashboard: Dashboard, level: Level = "paper") -> ReleaseStore:
    """The releases of the paper account, or those of the live one."""
    live = account_of(dashboard, "live") if level == "live" else None
    return ReleaseStore.for_mode(database_of(dashboard) if live is None else live.releases_db, level)


def _level(text: str) -> Level:
    """The level that a page named. Raises ``ActionRefused``."""
    if text == "paper":
        return "paper"
    if text == "live":
        return "live"
    msg = "A release is for paper trading or for live trading."
    raise ActionRefused(msg)


def one_line(text: str, what: str, most: int) -> str:
    """*text* from a page as one line that can be an argument. Raises ``ActionRefused``."""
    found = " ".join(text.split())
    if not found.isprintable() or INPUT_PLACEHOLDER in found:
        msg = f"The {what} has characters that cannot be used."
        raise ActionRefused(msg)
    if len(found) > most:
        msg = f"The {what} is too long. Use at most {most} characters."
        raise ActionRefused(msg)
    return found


def refuse(dashboard: Dashboard, request: Request, message: str, status_code: int = 400) -> Response:
    return error_response(dashboard, request.headers, status_code, "Not done", message)


# ── What the accounts have ───────────────────────────────────────────────


def accounts_listing(dashboard: Dashboard, name: str, level: Level = "paper") -> list[str]:
    """The modes of the accounts of *level* whose portfolio lists *name*, of those that read these releases.

    For "paper" these are the accounts that are not live, so a dry run counts too.
    Raises ``ConfigurationError`` if a config cannot be read.
    """
    live = account_of(dashboard, "live") if level == "live" else None
    database = database_of(dashboard) if live is None else live.releases_db
    return [
        account.mode
        for account in dashboard.settings.accounts
        if (account.mode == "live") == (level == "live")
        and account.releases_db == database
        and name in check_account(account.config_path).execution.strategies
    ]


def _held(dashboard: Dashboard, name: str) -> dict[str, float]:
    """Positions that the account of research has under the release *name*. Raises ``ReleaseError``."""
    storage = dashboard.settings.research.storage
    state_db = Path(storage.live_state_db).resolve()
    if not state_db.exists() or name not in _releases(dashboard).names():
        return {}
    positions, _ = what_is_open(name, state_db, Path(storage.audit_db).resolve())
    return positions


@dataclass(frozen=True)
class Released:
    """A release in use, as the Strategies page lists it."""

    name: str
    strategy: str
    since: str
    note: str
    run_id: str
    level: str
    problem: str
    can_go_live: bool = False
    """A release on paper that is not the one in use in the live account, while there is one."""


def released(dashboard: Dashboard) -> tuple[list[Released], str | None]:
    """Every release in use on paper and in the live account, and why they cannot be read.

    Those of the live account are only looked for if ``dashboard.yaml`` has one.
    """
    found: list[Released] = []
    try:
        live = account_of(dashboard, "live")
        stores = [_releases(dashboard), *([] if live is None else [_releases(dashboard, "live")])]
        in_live = {}
        if live is not None:
            in_live = {name: stores[1].get_id(name) for name in stores[1].names()}
        for store in stores:
            for name in store.names():
                try:
                    item = store.get(name)
                except ReleaseError as exc:
                    found.append(Released(name, "", "", "", "", store.level, str(exc)))
                    continue
                found.append(
                    Released(
                        name,
                        item.form.strategy,
                        day_words(item.created_at),
                        item.note or "",
                        item.run_id,
                        store.level,
                        "",
                        can_go_live=store.level == "paper"
                        and live is not None
                        and in_live.get(name) != item.release_id,
                    )
                )
    except (ReleaseError, *READ_ERRORS) as exc:
        logger.warning("The releases cannot be read: %s", exc, extra=_DOMAIN)
        return [], "The releases cannot be read. The research database may be in use or damaged."
    return sorted(found, key=lambda one: (one.name, one.level)), None


# ── The Promote page ─────────────────────────────────────────────────────


def _run_facts(dashboard: Dashboard, run_id: str, strategy: str) -> dict[str, Any]:
    """Key figures of the run, from what is stored, and how long it took."""
    facts: dict[str, Any] = {"figures": [], "beside": None, "period": None, "duration": None, "several": False}
    try:
        store = backtest_store(dashboard)
        run = store.run(run_id)
        if run is None:
            return facts
        currency = currency_of(dashboard)
        facts["period"] = period_words(run)
        facts["duration"] = _duration(run)
        facts["several"] = len(run.entries) > 1
        view = run.metrics.get(currency)
        if run.status != "finished" or not isinstance(view, dict):
            return facts
        equity = store.equity(run_id, currency).get("", [])
        trades = store.trades(run_id)
        facts["figures"] = figure_lines(data.summary_figures(view, equity, trades, currency), currency)
        tables = beside_holding(run, store.strategies(run_id), store, currency)
        facts["beside"] = next((table for table in tables if table["scope"] == strategy), tables[0] if tables else None)
    except READ_ERRORS as exc:
        logger.warning("The figures of run %s cannot be read: %s", run_id, exc, extra=_DOMAIN)
    return facts


def _duration(run: data.Run) -> str | None:
    """How long the saved run took, in words."""
    if not run.finished_at:
        return None
    seconds = (datetime.fromisoformat(run.finished_at) - datetime.fromisoformat(run.created_at)).total_seconds()
    if seconds < 60:  # noqa: PLR2004
        return "less than a minute"
    minutes = round(seconds / 60)
    return f"about {minutes} minute{'' if minutes == 1 else 's'}"


async def _preview(dashboard: Dashboard, run_id: str, strategy: str, name: str) -> dict[str, Any]:
    """The answer of the dry run, or ``{"problem": why there is none}``."""
    if not _RUN_ID.fullmatch(run_id) or not NAME_PATTERN.fullmatch(strategy):
        return {"problem": "Open the run of a finished check on unseen data and press Promote there."}
    try:
        name = one_line(name, "name", _MAX_NAME)
    except ActionRefused as exc:
        return {"problem": str(exc)}
    arguments = [
        "promote",
        f"--run={run_id}",
        f"--strategy={strategy}",
        *([f"--as={name}"] if name else []),
        "--dry-run",
        "--json",
    ]
    _, answer = await short_research(dashboard.settings.research_config_path, arguments, _WHAT)
    if not answer["ok"]:
        return {"problem": " ".join(str(item["text"]) for item in answer["problems"])}
    return {"problem": None, **answer}


def _offered(dashboard: Dashboard, found: dict[str, Any]) -> tuple[float | None, float | None, str, str | None]:
    """The weight that the release would get, the equity to start with, its currency, and why no amount is known."""
    database = database_of(dashboard)
    account = next(
        (a for a in dashboard.settings.accounts if a.mode == "paper" and a.releases_db == database),
        None,
    )
    weight = found["in_portfolio"]["weight"]
    if account is None:
        return weight, None, "", "No paper account of the dashboard reads these releases."
    try:
        risk = check_account(account.config_path).risk
    except ConfigurationError as exc:
        return weight, None, "", f"The config of the paper account cannot be read. {exc}"
    if weight is None:
        portfolio, problem = portfolio_of(dashboard, account.mode)
        if portfolio is None:
            return None, None, "", problem
        offer = default_weight([entry.weight for entry in portfolio.portfolio.strategies.values()])
        if offer is None:
            return None, None, "", "The weights in the portfolio add up to 100% already."
        weight = float(offer) / 100
    return weight, risk.initial_equity, risk.base_currency, None


def _falls(dashboard: Dashboard, found: dict[str, Any]) -> dict[str, Any] | None:
    """The two limits of the drift check in words. ``None`` if falls will not be judged."""
    drift = found["drift"]
    if drift is None:
        return None
    weight, equity, currency, problem = _offered(dashboard, found)
    rows = [
        {
            "fall": formatting.percent(drift[key]),
            "often": f"{drift[share] * 100:g}",
            "level": level,
            "amount": None
            if weight is None or equity is None
            else formatting.money(drift[key] * weight * equity, currency),
        }
        for key, share, level in (
            ("look", "look_share", "Look at it when you can"),
            ("act", "act_share", "Look at it soon"),
        )
    ]
    return {
        "rows": rows,
        "days": drift["days"],
        "weight": None if weight is None else formatting.percent(weight),
        "equity": None if equity is None else formatting.money(equity, currency),
        "problem": problem,
    }


async def _context(
    dashboard: Dashboard, run_id: str, strategy: str, name: str, note: str, choice: str
) -> dict[str, Any]:
    found = await _preview(dashboard, run_id, strategy, name)
    facts = await run_in_threadpool(_run_facts, dashboard, run_id, strategy) if _RUN_ID.fullmatch(run_id) else None
    keep = choice == "keep"
    falls = await run_in_threadpool(_falls, dashboard, found) if found["problem"] is None else None
    positions: dict[str, float] = {}
    blocker: str | None = None
    if found["problem"] is None:
        holds = found["holds"]
        if found["replaces"] is not None and holds is not None:
            if "problem" in holds:
                blocker = "Whether the release that it replaces holds a position is not known."
            else:
                positions = holds["positions"]
        if not found["can_promote"]:
            blocker = "It cannot be promoted while a stage is missing."
        elif found["problems"]:
            blocker = "It cannot be promoted while there is a problem."
        elif blocker is None and positions and not keep:
            blocker = "Close the position first, or choose that the new release takes it over."
    return {
        "preview": found,
        "facts": facts,
        "falls": falls,
        "askable": bool(_RUN_ID.fullmatch(run_id) and NAME_PATTERN.fullmatch(strategy)),
        "run_id": run_id,
        "strategy": strategy,
        "name": name or found.get("name") or strategy,
        "note": note,
        "keep": keep,
        "positions": positions,
        "blocker": blocker,
        "most": _MAX_TEXT,
    }


@router.get("/promote")
async def promote_page(
    request: Request, run: str = "", strategy: str = "", name: str = "", note: str = "", choice: str = ""
) -> HTMLResponse:
    """What would trade, what is missing, and the button."""
    dashboard = _dashboard(request)
    context = await _context(dashboard, run, strategy, name, note, choice)
    return dashboard.page("promote.html", "/strategies", 200, **context)


@router.get("/parts/promote")
async def promote_part(
    request: Request, run: str = "", strategy: str = "", name: str = "", note: str = "", choice: str = ""
) -> HTMLResponse:
    """The same, asked again after the name or the choice changed."""
    dashboard = _dashboard(request)
    context = await _context(dashboard, run, strategy, name, note, choice)
    return dashboard.render("parts/promote.html", **context)


@router.get("/promote/confirm")
async def confirm_promote(
    request: Request, run: str = "", strategy: str = "", name: str = "", note: str = "", choice: str = ""
) -> Response:
    """The sentence to agree to before the promotion is queued."""
    dashboard = _dashboard(request)
    context = await _context(dashboard, run, strategy, name, note, choice)
    found = context["preview"]
    if reason := found["problem"] or context["blocker"]:
        problems = " ".join(found.get("problems", []))
        return refuse(dashboard, request, f"{reason} {problems}".strip())
    duration = (context["facts"] or {}).get("duration")
    sentence = (
        f"The backtest of {strategy} is repeated first, which takes about as long as the backtest did"
        f"{f' ({duration})' if duration else ''}. "
        "Nothing trades until the release is added to the portfolio or trading is restarted."
    )
    if found["replaces"] is not None:
        sentence += f" It replaces the release {found['name']} that is in use now."
    if context["positions"]:
        sentence += " The new release takes over its position."
    return dashboard.render(
        "parts/confirm.html",
        title=f"Promote {strategy} as {found['name']}?",
        sentence=sentence,
        url="/promote",
        values={"run": run, "strategy": strategy, "name": found["name"], "note": note, "choice": choice},
        button="Promote",
    )


def queue_job(
    request: Request, action: str, target: str, details: dict[str, object], add: Callable[[int], int]
) -> Response:
    """Record the action, queue the job and go to its page."""
    dashboard = _dashboard(request)
    numbers: list[int] = []

    def work(action_id: int) -> str:
        numbers.append(add(action_id))
        return f"Queued as run {numbers[0]}."

    outcome = dashboard.actions.run_numbered(request_info(request), action, target, details, work, confirmed=True)
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Redirect": f"/runs/{numbers[0]}"})
    return refuse(dashboard, request, outcome.result, 400 if outcome.status == "refused" else 500)


def not_twice(queue: JobQueue, kind: str, argument: str) -> None:
    if any(job.kind == kind and argument in job.arguments for job in (*queue.active(), *queue.queued())):
        msg = "This is already waiting or running. See Runs."
        raise ActionRefused(msg)


@router.post("/promote")
def promote(
    request: Request,
    run: Annotated[str, Form()] = "",
    strategy: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    choice: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    """Queue ``research.py promote``, which checks everything again."""
    dashboard = _dashboard(request)
    queue: JobQueue = request.app.state.jobs

    def add(action_id: int) -> int:
        if confirmed != "yes":
            msg = "This action needs to be confirmed."
            raise ActionRefused(msg)
        if not _RUN_ID.fullmatch(run) or not NAME_PATTERN.fullmatch(strategy) or not NAME_PATTERN.fullmatch(name):
            msg = "Not a run, a strategy or a name. Use small letters, digits and underscores for the name."
            raise ActionRefused(msg)
        text = one_line(note, "note", _MAX_TEXT)
        try:
            positions = _held(dashboard, name)
        except ReleaseError as exc:
            raise ActionRefused(f"{str(exc)[:1].upper()}{str(exc)[1:]}.") from exc
        if positions and choice != "keep":
            msg = f"{name} holds a position. Close it on the page of paper trading first."
            raise ActionRefused(msg)
        not_twice(queue, RELEASE_PROMOTE.name, f"--as={name}")
        arguments = [
            _config_option(dashboard),
            "promote",
            f"--run={run}",
            f"--strategy={strategy}",
            f"--as={name}",
            *([f"--note={text}"] if text else []),
            "--json",
        ]
        return queue.add(RELEASE_PROMOTE.name, RELEASE_PROMOTE.title, arguments, action_id)

    return queue_job(request, "releases.promote", name, {"run": run, "strategy": strategy, "choice": choice}, add)


# ── Releases that would open nothing (R18) ───────────────────────────────


class _Blocked:
    """Runs ``research.py recheck --dry-run`` of one account, one call at a time, and remembers its good answer."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._kept: tuple[tuple[object, ...], list[dict[str, str]]] | None = None

    async def get(
        self, database: Path, config: Path, portfolio: str | Path | None
    ) -> tuple[list[dict[str, str]], str | None]:
        """Name and reason of each, or why that is not known."""
        configs = [config, *([Path(portfolio).resolve()] if portfolio else [])]
        async with self._lock:
            try:
                # Taken before the command runs: what changes meanwhile is worked out again next time.
                files = await run_in_threadpool(state_of_files, database, *configs)
            except OSError as exc:
                logger.warning("Cannot look at the files of the releases: %s", exc, extra=_DOMAIN)
                return [], "The research database or the config cannot be read."
            if self._kept is not None and self._kept[0] == files:
                return self._kept[1], None
            status_code, answer = await _wait_for_turn(config)
            if status_code != 200 or not answer["ok"]:  # noqa: PLR2004
                return [], " ".join(str(item["text"]) for item in answer["problems"])
            found = [
                {"name": str(line["name"]), "reason": str(line["text"])}
                for line in answer["lines"]
                if line["status"] != "ready"
            ]
            self._kept = files, found
            return found, None


async def _wait_for_turn(config: Path) -> tuple[int, dict[str, Any]]:
    """The command. While another short one only reads, it waits for its turn."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        status_code, answer = await short_research(
            config, ["recheck", "--dry-run", "--json"], "check of the releases", own_turn=True, every_line=True
        )
        if status_code != 429 or loop.time() >= deadline:  # noqa: PLR2004 - another one runs
            return status_code, answer
        await asyncio.sleep(_RETRY_SECONDS)


async def _live_blocked(dashboard: Dashboard, kept: _Blocked) -> tuple[list[dict[str, str]], str | None]:
    """The same for the live account. Nothing is run without a live account or without a live release."""
    live = account_of(dashboard, "live")
    if live is None:
        return [], None
    try:
        names = await run_in_threadpool(_releases(dashboard, "live").names)
    except ReleaseError as exc:
        logger.warning("The live releases cannot be read: %s", exc, extra=_DOMAIN)
        return [], "The releases cannot be read."
    if not names:
        return [], None
    return await kept.get(live.releases_db, live.config_path, live.portfolio_file)


@router.get("/parts/releases/blocked")
async def blocked_part(request: Request) -> HTMLResponse:
    """The releases that would open no new positions. Loaded after the page that includes it."""
    dashboard = _dashboard(request)
    if not hasattr(request.app.state, "blocked_releases"):
        request.app.state.blocked_releases = {"paper": _Blocked(), "live": _Blocked()}
    kept: dict[str, _Blocked] = request.app.state.blocked_releases
    blocked, problem = await kept["paper"].get(
        database_of(dashboard),
        dashboard.settings.research_config_path,
        dashboard.settings.research.storage.portfolio_file,
    )
    live_blocked, live_problem = await _live_blocked(dashboard, kept["live"])
    groups = [
        {"level": "paper", "blocked": blocked, "problem": problem},
        {"level": "live", "blocked": live_blocked, "problem": live_problem},
    ]
    return dashboard.render("parts/blocked_releases.html", groups=groups)


@router.post("/releases/recheck")
def recheck(
    request: Request, name: Annotated[list[str] | None, Form()] = None, level: Annotated[str, Form()] = "paper"
) -> Response:
    """Queue ``research.py recheck`` of the releases that were named, with the config of their account."""
    dashboard = _dashboard(request)
    queue: JobQueue = request.app.state.jobs
    names = name or []

    def add(action_id: int) -> int:
        wanted = _level(level)
        config = _config_of(dashboard, wanted)
        try:
            known = _releases(dashboard, wanted).names()
        except ReleaseError as exc:
            raise ActionRefused(str(exc)) from exc
        if not names or any(item not in known for item in names):
            msg = "There is no such release in use."
            raise ActionRefused(msg)
        arguments = [f"--config={config}", "recheck", *names, "--json"]
        if any(
            job.kind == RELEASE_RECHECK.name and list(job.arguments) == arguments
            for job in (*queue.active(), *queue.queued())
        ):
            msg = "This is already waiting or running. See Runs."
            raise ActionRefused(msg)
        title = "Recheck live releases" if wanted == "live" else RELEASE_RECHECK.title
        return queue.add(RELEASE_RECHECK.name, title, arguments, action_id)

    return queue_job(request, "releases.recheck", ", ".join(names), {"names": names, "level": level}, add)


# ── Retiring ─────────────────────────────────────────────────────────────


def _config_of(dashboard: Dashboard, level: Level) -> Path:
    """The config with which the releases of *level* are changed. Raises ``ActionRefused``."""
    if level == "paper":
        return dashboard.settings.research_config_path
    live = account_of(dashboard, "live")
    if live is None:
        msg = "There is no live account in config/dashboard.yaml."
        raise ActionRefused(msg)
    return live.config_path


def _must_not_be_listed(dashboard: Dashboard, name: str, level: Level) -> None:
    try:
        modes = accounts_listing(dashboard, name, level)
    except ConfigurationError as exc:
        msg = f"Not retired, because a config cannot be read: {exc}"
        raise ActionRefused(msg) from exc
    if modes:
        pages = " and ".join(f"/trading/{mode}" for mode in modes)
        msg = f"{name} is in the portfolio. Take it out on {pages} first."
        raise ActionRefused(msg)


@router.get("/releases/{name}/confirm-retire")
def confirm_retire(request: Request, name: str, level: str = "paper") -> Response:
    """The dialog that asks for the reason."""
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    dashboard = _dashboard(request)
    try:
        wanted = _level(level)
        _config_of(dashboard, wanted)
        _must_not_be_listed(dashboard, name, wanted)
    except ActionRefused as exc:
        return refuse(dashboard, request, str(exc))
    return dashboard.render("parts/retire.html", name=name, level=wanted, most=_MAX_TEXT)


@router.post("/releases/{name}/retire")
def retire(
    request: Request,
    name: str,
    reason: Annotated[str, Form()] = "",
    level: Annotated[str, Form()] = "paper",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    """Run ``research.py retire``, which refuses while the account holds something."""
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    dashboard = _dashboard(request)

    def work() -> str:
        text = one_line(reason, "reason", _MAX_TEXT)
        if not text:
            msg = "Say why it is retired."
            raise ActionRefused(msg)
        wanted = _level(level)
        config = _config_of(dashboard, wanted)
        _must_not_be_listed(dashboard, name, wanted)
        arguments = ["retire", name, f"--reason={text}", "--json"]
        status_code, answer = from_thread.run(partial(short_research, config, arguments, "retirement", every_line=True))
        if status_code != 200 or not answer["ok"]:  # noqa: PLR2004
            raise ActionRefused(" ".join(str(item["text"]) for item in answer["problems"]))
        last = answer["lines"][-1] if answer["lines"] else None
        if last is None or last["status"] != "retired":
            raise ActionRefused(f"{name}: {last['text']}" if last else "The command said nothing.")
        return f"Retired the {'live ' if wanted == 'live' else ''}release {name}."

    outcome = dashboard.actions.run(
        request_info(request),
        "releases.retire",
        name,
        {"reason": reason, "level": level},
        work,
        confirmed=confirmed == "yes",
    )
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    return refuse(dashboard, request, outcome.result, 400 if outcome.status == "refused" else 500)
