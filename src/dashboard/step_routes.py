"""The steps of a built strategy: their list, the form of the ranges, and the start of the work (R85, R86).

The dashboard runs no step. It writes the command of ``research.py`` and the queue of
jobs runs it. What can be tried is decided by ``check_ranges()``, as for the command.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from src.core.research_store import ResearchPeriods, ResearchStore
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.backtest_shared import backtest_store, day_words, prices_root, services
from src.dashboard.jobs import INPUT_PLACEHOLDER, RESEARCH_CYCLE, RESEARCH_STEP
from src.dashboard.preview_routes import short_research
from src.dashboard.security import error_response
from src.dashboard.step_words import (
    READ_ERRORS,
    STEP_STATES,
    STEPS,
    UNTIL,
    built_versions,
    database_of,
    number_places,
    result_line,
    state_of,
    symbol_of,
)
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import IBKR, list_providers, provider_root
from src.strategy.ranges import MOST_COMBINATIONS, Range, check_ranges, numbers_of


if TYPE_CHECKING:
    from collections.abc import Mapping

    from starlette.responses import HTMLResponse

    from src.core.definitions import StoredDefinition
    from src.dashboard.jobs import JobQueue
    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard
    from src.strategy.ranges import NumberField


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES: tuple[Page, ...] = ()
"""The steps are reached from a strategy."""

router = APIRouter()

_RANGE_FIELDS = ("try", "from", "to", "step", "tie")
_UNREADABLE = "The saved steps cannot be read. The research database may be in use or damaged."
_REACH_CHECK = frozenset({"", "check", "costs", "stress", "monte-carlo", "correlation"})
"""Values of ``--until`` with which a full cycle goes on to the check on unseen data."""
_SOURCE_STEPS = frozenset({"costs", "stress", "monte_carlo", "correlation"})
"""The steps that begin at a saved run."""


def _known_version(versions: list[StoredDefinition], text: str) -> StoredDefinition:
    """The version that a page named, the newest without one."""
    if not text:
        return versions[0]
    found = next((item for item in versions if text == str(item.version)), None)
    if found is None:
        msg = "There is no such version of this strategy."
        raise ActionRefused(msg)
    return found


def _default_start(store: ResearchStore, name: str, versions: list[StoredDefinition]) -> date | None:
    """The first day of the newest finished search, or of the newest finished backtest to develop."""
    found = [made for item in versions for made in store.develop_starts(name, item.version)]
    found += [
        (step.created_at, step.start)
        for step in store.steps(name)
        if step.step == "search" and step.status == "finished"
    ]
    return max(found)[1] if found else None


def _refuse(dashboard: Dashboard, request: Request, message: str, status_code: int = 400) -> Response:
    return error_response(dashboard, request.headers, status_code, "Not done", message)


# ── The list of steps ────────────────────────────────────────────────────


@dataclass(frozen=True)
class _StepRow:
    step_id: str
    title: str
    version: str
    days: str
    state: str
    status: str
    line: str
    created_at: str
    created_by: str


def _list_context(dashboard: Dashboard, queue: JobQueue, name: str) -> dict[str, object]:
    versions = built_versions(dashboard, name)
    newest = versions[0]
    store = ResearchStore(database_of(dashboard))
    rows: list[_StepRow] = []
    problem = None
    tested, unseen, start = 0, None, None
    try:
        for step in store.steps(name):
            state, _ = state_of(queue, step)
            words = STEPS.get(step.step)
            days = f"{day_words(step.first_day or step.start)} to {day_words(step.last_day)}"
            rows.append(
                _StepRow(
                    step_id=step.step_id,
                    title=words.title if words else step.step,
                    version="Code" if step.version is None else str(step.version),
                    days=days if step.last_day else f"From {day_words(step.start)}",
                    state=STEP_STATES.get(state, state),
                    status=state.partition(",")[0],
                    line=result_line(step) or (step.error or ""),
                    created_at=step.created_at,
                    created_by=step.created_by,
                )
            )
        tested = store.versions_tested(name)
        unseen = ResearchPeriods(database_of(dashboard)).unseen_from(name)
        start = _default_start(store, name, versions)
    except READ_ERRORS as exc:
        logger.warning("Research steps cannot be read: %s", exc, extra=_DOMAIN)
        problem = _UNREADABLE
    return {
        "name": name,
        "symbol": symbol_of(newest.definition, newest.symbol),
        "versions": [item.version for item in versions],
        "rows": rows,
        "problem": problem,
        "tested": tested,
        "unseen": None if unseen is None else day_words(unseen),
        "start": "" if start is None else start.isoformat(),
        "steps": STEPS,
        "until": UNTIL,
    }


@router.get("/strategies/{name}/steps")
def steps(request: Request, name: str) -> HTMLResponse:
    """All steps of a strategy, newest first, and the buttons that start one."""
    dashboard, queue = services(request)
    return dashboard.page("steps.html", "/strategies", 200, **_list_context(dashboard, queue, name))


# ── The form of the ranges ───────────────────────────────────────────────


def _providers(dashboard: Dashboard, version: StoredDefinition) -> list[str]:
    """IBKR, and every other provider that has bars of all symbols of the strategy."""
    root = prices_root(dashboard)
    definition = version.definition
    symbols = definition.get("symbols") or [version.symbol]
    found = [IBKR]
    try:
        for provider in list_providers(root):
            store = ParquetStore(provider_root(root, provider))
            if provider != IBKR and all(store.read(str(s), "STK", "1 day") is not None for s in symbols):
                found.append(provider)
    except READ_ERRORS as exc:
        logger.warning("Cannot list the providers: %s", exc, extra=_DOMAIN)
    return found


def _numbers(version: StoredDefinition) -> list[NumberField]:
    try:
        return numbers_of(dict(version.definition))
    except ValueError as exc:
        msg = f"This version can no longer be read: {exc}"
        raise ActionRefused(msg) from exc


@router.get("/strategies/{name}/search")
def search_form(request: Request, name: str, version: str = "") -> HTMLResponse:
    """The numbers of a version, each with the values to try."""
    dashboard, _ = services(request)
    versions = built_versions(dashboard, name)
    problem = None
    shown = versions[0]
    numbers: list[NumberField] = []
    start: date | None = None
    try:
        shown = _known_version(versions, version)
        numbers = _numbers(shown)
        start = _default_start(ResearchStore(database_of(dashboard)), name, versions)
    except ActionRefused as exc:
        problem = str(exc)
    except READ_ERRORS as exc:
        logger.warning("Research steps cannot be read: %s", exc, extra=_DOMAIN)
        problem = _UNREADABLE
    return dashboard.page(
        "search.html",
        "/strategies",
        name=name,
        version=shown.version,
        versions=[item.version for item in versions],
        numbers=numbers,
        places=number_places(numbers),
        providers=_providers(dashboard, shown),
        start="" if start is None else start.isoformat(),
        today=datetime.now(UTC).date().isoformat(),
        most=MOST_COMBINATIONS,
        until=UNTIL,
        steps=STEPS,
        problem=problem,
    )


# ── What the forms send ──────────────────────────────────────────────────


async def _posted(request: Request) -> dict[str, str]:
    sent = await request.form(max_fields=2000, max_files=0)
    return {name: value.strip() for name, value in sent.items() if isinstance(value, str)}


Posted = Annotated[dict[str, str], Depends(_posted)]


class _Problems(ActionRefused):
    """What is wrong with the fields of the form, by the ID of the place where it is said."""

    def __init__(self, found: Mapping[str, str]) -> None:
        super().__init__("Not started. Correct what is marked.")
        self.found = found


def _values(path: str, fields: Mapping[str, str], number: NumberField) -> tuple[int | float, ...]:
    """The list that from, to and step make. Raises ``ValueError`` with what is wrong."""
    parts = []
    for name in ("from", "to", "step"):
        text = fields.get(f"{name}-{path}", "").replace(",", ".")
        try:
            value = Decimal(text)
        except InvalidOperation:
            value = Decimal("NaN")
        if not value.is_finite() or abs(value) > Decimal("1e12"):
            msg = "enter from, to and step as numbers"
            raise ValueError(msg)
        parts.append(value)
    low, high, step = parts
    if step <= 0:
        msg = "the step must be more than 0"
        raise ValueError(msg)
    if high < low:
        msg = '"to" must not be smaller than "from"'
        raise ValueError(msg)
    if high - low >= step * MOST_COMBINATIONS:  # a quotient could overflow
        msg = f"this makes more than {MOST_COMBINATIONS:,} values"
        raise ValueError(msg)
    count = int((high - low) // step) + 1
    if count < 3:  # noqa: PLR2004 - a range needs a value with a neighbour on both sides
        msg = f"this makes {count} value{'' if count == 1 else 's'}, and a range needs at least 3"
        raise ValueError(msg)
    values = [low + step * index for index in range(count)]
    if number.whole:
        return tuple(int(value) if value == value.to_integral_value() else float(value) for value in values)
    return tuple(float(value) for value in values)


def _ranges(version: StoredDefinition, fields: Mapping[str, str]) -> list[Range]:
    """The ranges that the ticked numbers make. Raises ``_Problems`` beside their fields."""
    numbers = _numbers(version)
    places = {number.path: index for index, number in enumerate(numbers, start=1)}
    ticked = [number for number in numbers if fields.get(f"try-{number.path}")]
    tied = {number.path: fields.get(f"tie-{number.path}", "") for number in ticked}
    leaders = [number for number in ticked if not tied[number.path]]
    problems: dict[str, str] = {}
    for path, leader in tied.items():
        if leader and (leader == path or leader not in tied or tied[leader]):
            problems[f"range-{places[path]}"] = "tie it to a number that is tried and has its own values"
    ranges = []
    for number in leaders:
        together = [path for path, leader in tied.items() if leader == number.path]
        try:
            ranges.append(Range(paths=(number.path, *together), values=_values(number.path, fields, number)))
        except ValueError as exc:
            problems[f"range-{places[number.path]}"] = str(exc).removeprefix("Value error, ")
    if not ticked:
        problems["ranges"] = 'Tick "try" at one number at least.'
    if problems:
        raise _Problems(problems)
    for item in check_ranges(dict(version.definition), ranges):
        place = places.get(item["field"])
        key = "ranges" if place is None else f"range-{place}"
        problems[key] = "; ".join(filter(None, (problems.get(key), item["text"])))
    if problems:
        raise _Problems(problems)
    return ranges


def _start_day(fields: Mapping[str, str], *, needed: bool) -> str:
    """The first day as ``YYYYMMDD``, or nothing."""
    text = fields.get("start", "")
    if not text:
        if needed:
            raise _Problems({"start": "Choose the first day."})
        return ""
    try:
        day = date.fromisoformat(text)
    except ValueError as exc:
        raise _Problems({"start": "This is not a date."}) from exc
    if day >= datetime.now(UTC).date():
        raise _Problems({"start": "The first day must be a date before today."})
    return f"{day:%Y%m%d}"


def _provider(dashboard: Dashboard, version: StoredDefinition, fields: Mapping[str, str]) -> str:
    chosen = fields.get("provider", "") or IBKR
    if chosen not in _providers(dashboard, version):
        raise _Problems({"provider": "There are no stored prices of these symbols from this provider."})
    return chosen


@dataclass(frozen=True)
class _Work:
    """A job that is ready to be queued."""

    kind: str
    title: str
    arguments: list[str]
    input_text: str | None
    unseen: bool
    """It shows the days that were kept aside."""


def _work(dashboard: Dashboard, name: str, fields: Mapping[str, str]) -> _Work:
    """The command that the form asks for. Raises ``ActionRefused``, and ``_Problems`` for single fields."""
    version = _known_version(built_versions(dashboard, name), fields.get("version", ""))
    step = fields.get("step", "")
    if step != "cycle" and step not in STEPS:
        msg = "Choose a step."
        raise ActionRefused(msg)
    named = [f"--version={version.version}"]
    run = fields.get("run", "")
    if run and (step in _SOURCE_STEPS or step == "cycle"):
        found = backtest_store(dashboard).run(run)
        if found is None or name not in found.names:
            msg = "There is no such run of this strategy."
            raise ActionRefused(msg)
        named.append(f"--run={found.run_id}")

    if step == "cycle":
        options, input_text, unseen = _cycle_options(version, fields)
        command = ["cycle", name, *named, *options, "--json"]
        kind, title = RESEARCH_CYCLE.name, f"Full cycle of {name} version {version.version}"
    else:
        input_text, unseen = None, step == "check"
        if step == "search":
            input_text = _ranges_text(version, fields)
            named += [
                f"--start={_start_day(fields, needed=True)}",
                f"--ranges={INPUT_PLACEHOLDER}",
                f"--provider={_provider(dashboard, version, fields)}",
            ]
        command = ["step", STEPS[step].command, name, *named, "--json"]
        kind, title = RESEARCH_STEP.name, f"{STEPS[step].title} of {name} version {version.version}"
    arguments = [f"--config={dashboard.settings.research_config_path}", *command]
    return _Work(kind, title, arguments, input_text, unseen)


def _ranges_text(version: StoredDefinition, fields: Mapping[str, str]) -> str:
    return json.dumps([item.model_dump(mode="json") for item in _ranges(version, fields)])


def _cycle_options(version: StoredDefinition, fields: Mapping[str, str]) -> tuple[list[str], str | None, bool]:
    """The options of the full cycle, its ranges, and whether it goes on to the unseen days."""
    until = fields.get("until", "")
    if until not in {value for value, _ in UNTIL}:
        msg = "Choose where the cycle stops."
        raise ActionRefused(msg)
    ticked = any(key.startswith("try-") for key in fields)
    if fields.get("from") == "search":
        if fields.get("provider", "") not in ("", IBKR):
            raise _Problems({"provider": "The full cycle uses IBKR's prices only."})
        if not ticked:
            raise _Problems({"ranges": 'Tick "try" at one number at least, or start the cycle on the Steps page.'})
    options = []
    if start := _start_day(fields, needed=ticked):
        options.append(f"--start={start}")
    input_text = None
    if ticked:
        input_text = _ranges_text(version, fields)
        options.append(f"--ranges={INPUT_PLACEHOLDER}")
    if until:
        options.append(f"--until={until}")
    return options, input_text, until in _REACH_CHECK


def _problems_answer(dashboard: Dashboard, fields: Mapping[str, str], found: Mapping[str, str]) -> HTMLResponse:
    """What is wrong, beside each field. The form keeps what was entered."""
    places = ["step"]
    if fields.get("from") == "search":
        # The number of places that the form has.
        count = fields.get("numbers", "")
        total = int(count) if count.isascii() and count.isdigit() and len(count) < 5 else 0  # noqa: PLR2004
        places += [f"range-{index}" for index in range(1, total + 1)]
        places += ["ranges", "start", "provider"]
    texts = {place: found.get(place, "") for place in places}
    if found:
        texts["step"] = "Not started. Correct what is marked."
        rest = [text for place, text in found.items() if place not in places]
        if rest:
            texts["step"] = " ".join(["Not started.", *rest])
    return dashboard.render("parts/step_problems.html", texts=texts)


def _confirmation(dashboard: Dashboard, name: str, fields: Mapping[str, str], step: str) -> HTMLResponse:
    """The dialog before work that uses up the unseen days."""
    tested = ResearchStore(database_of(dashboard)).versions_tested(name)
    share = dashboard.settings.research.backtest.oos_split_ratio
    first = "The full cycle goes on to the check on unseen data. " if step == "cycle" else ""
    count = "1 version has" if tested == 1 else f"{tested} versions have"
    sentence = (
        f"{first}The check shows what the last {share:.0%} of the days did, which were kept aside until now. "
        f"That cannot be taken back. {count} been tested so far, and each one makes the check stricter."
    )
    response = dashboard.render(
        "parts/confirm.html",
        title="Show the unseen days",
        sentence=sentence,
        url=f"/strategies/{name}/steps/start",
        values={key: value for key, value in fields.items() if key not in ("ask", "confirmed")},
        button="Show them and start",
    )
    response.headers["HX-Retarget"] = "#dialog-area"
    response.headers["HX-Reswap"] = "innerHTML"
    return response


def _ask(dashboard: Dashboard, request: Request, name: str, fields: Mapping[str, str]) -> Response:
    try:
        return _confirmation(dashboard, name, fields, fields.get("step", ""))
    except READ_ERRORS as exc:
        logger.warning("Cannot count the tested versions: %s", exc, extra=_DOMAIN)
        return _refuse(dashboard, request, _UNREADABLE, 500)


@router.post("/strategies/{name}/steps/start")
def start(request: Request, name: str, fields: Posted) -> Response:
    """Queue one step or the full cycle. What shows the unseen days needs ``confirmed=yes``.

    With ``ask=yes`` and without it, the answer is the dialog that asks.
    """
    dashboard, queue = services(request)
    try:
        work = _work(dashboard, name, fields)
    except _Problems as exc:
        return _problems_answer(dashboard, fields, exc.found)
    except ActionRefused as exc:
        return _refuse(dashboard, request, str(exc))
    except READ_ERRORS as exc:
        logger.warning("Cannot prepare a step: %s", exc, extra=_DOMAIN)
        return _refuse(dashboard, request, _UNREADABLE, 500)

    confirmed = fields.get("confirmed") == "yes"
    if work.unseen and not confirmed and fields.get("ask") == "yes":
        return _ask(dashboard, request, name, fields)

    number: list[int] = []

    def add(action_id: int) -> str:
        number.append(queue.add(work.kind, work.title, work.arguments, action_id, input_text=work.input_text))
        return f"Queued as run {number[0]}."

    outcome = dashboard.actions.run_numbered(
        request_info(request),
        "research.unseen" if work.unseen else "jobs.start",
        work.kind,
        {"strategy": name, "arguments": work.arguments, "ranges": work.input_text},
        add,
        confirmed=confirmed,
    )
    if outcome.status != "done":
        return _refuse(dashboard, request, outcome.result, 400 if outcome.status == "refused" else 500)
    return Response(status_code=204, headers={"HX-Redirect": f"/runs/{number[0]}"})


# ── The estimate ─────────────────────────────────────────────────────────


def _duration_words(seconds: float) -> str:
    if seconds < 90:  # noqa: PLR2004
        return f"{max(round(seconds), 1)} seconds"
    if seconds < 5400:  # noqa: PLR2004
        return f"{round(seconds / 60)} minutes"
    return f"{seconds / 3600:.1f} hours"


def _estimate_words(answer: Mapping[str, Any]) -> str:
    left = (
        f" {answer['left_out']:,} more are left out, because the strategy refuses them." if answer["left_out"] else ""
    )
    processes = answer["processes"]
    return (
        f"{answer['combinations']:,} combinations to try.{left} About {_duration_words(answer['seconds'])} "
        f"on {processes} processor core{'' if processes == 1 else 's'}."
    )


def _estimate_work(dashboard: Dashboard, name: str, fields: Mapping[str, str]) -> tuple[list[str], str]:
    """The arguments of the estimate and the ranges. Raises as ``_work()``."""
    work = _work(dashboard, name, {**fields, "step": "search"})
    assert work.input_text is not None
    words = [a for a in work.arguments[1:] if not a.startswith("--ranges=")]
    words.insert(-1, "--ranges=-")
    words.insert(-1, "--estimate")
    return words, work.input_text


@router.post("/strategies/{name}/search/estimate")
async def estimate(request: Request, name: str, fields: Posted) -> Response:
    """How long the search would take, from ``research.py step search --estimate``."""
    dashboard, _ = services(request)
    try:
        arguments, ranges = await run_in_threadpool(_estimate_work, dashboard, name, fields)
    except _Problems as exc:
        return _problems_answer(dashboard, fields, exc.found)
    except ActionRefused as exc:
        return _refuse(dashboard, request, str(exc))
    except READ_ERRORS as exc:
        logger.warning("Cannot prepare an estimate: %s", exc, extra=_DOMAIN)
        return _refuse(dashboard, request, _UNREADABLE, 500)

    config = dashboard.settings.research_config_path
    status_code, answer = await short_research(config, arguments, "estimate", ranges)
    text, problem = "", ""
    try:
        if answer["ok"]:
            text = _estimate_words(answer)
        else:
            problem = " ".join(str(item["text"]) for item in answer["problems"])
    except (KeyError, TypeError, ValueError):
        problem = "The estimate did not work. The log of the dashboard has the details."
    if status_code != 200:  # noqa: PLR2004
        text = ""
    return dashboard.render("parts/step_estimate.html", text=text, problem=problem)
