"""The page that compares runs, and the pages and actions of the reference runs (R12).

The comparison is that of ``src.core.backtest_compare``, which ``research.py``
uses too. The check of the reference runs is ``research.py reference check``,
in the queue: the dashboard repeats no backtest itself.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Query, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from src.core import backtest_results as data
from src.core.backtest_compare import RunData, compare_runs
from src.core.backtest_references import ReferenceStore
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.backtest_shared import (
    backtest_store,
    count_words,
    currency_of,
    day_words,
    decimal_words,
    figure_lines,
    known_run,
    money_words,
    period_words,
    reason_words,
    services,
    share_words,
    version_words,
)
from src.dashboard.formatting import NONE, money
from src.dashboard.jobs import REFERENCE_CHECK
from src.dashboard.security import error_response


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from starlette.responses import HTMLResponse

    from src.core.backtest_references import Reference
    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

PAGES: tuple[Page, ...] = ()
"""Both pages are reached from the list of backtests."""

router = APIRouter()

_LETTERS = "ABCD"
_MAX_TRADES_SHOWN = 100
_CHART_NAME = 40
_READ_PROBLEMS = (sqlite3.Error, ValueError, KeyError, TypeError, OSError)
_DAY_NAMES = frozenset({"First day", "Last day", "Start asked for", "End asked for", "Unseen days from"})
_OUTCOMES = {"same": "Same", "differs": "Differs", "failed": "Could not be repeated", None: "Not checked yet"}
_SHARE_FIGURES = frozenset({"Return", "Yearly return", "Largest drawdown", "Average drawdown", "Winners"})
_MONEY_FIGURES = frozenset(
    {"Final equity", "Starting equity", "Average trade", "Average winning trade", "Average losing trade"}
)


# ── Words ────────────────────────────────────────────────────────────────


def _setting_words(name: str, value: object) -> str:
    """One value of a setting that differs."""
    words = str(value)
    if value is None:
        words = "Not set"
    elif isinstance(value, bool):
        words = "Yes" if value else "No"
    elif isinstance(value, list):
        words = ", ".join(str(item) for item in value) or "None"
    elif isinstance(value, float) and name.startswith("Starting equity in "):
        words = money(value, name.rpartition(" ")[2])
    elif isinstance(value, float):
        words = f"{int(value):,}" if value.is_integer() else f"{value:.10g}"
    elif name in _DAY_NAMES:
        words = day_words(words)
    elif name == "Atlas version":
        words = version_words(words)
    return words


def _value_words(name: str, value: object, currency: str) -> str:
    """One value of a trade or a figure that differs, by the words for it."""
    words = str(value)
    if value is None:
        words = NONE
    elif name.endswith(" day"):
        words = day_words(words)
    elif name == "Why it closed":
        words = reason_words(value)
    elif data.number(value) is None:
        pass
    elif name in _SHARE_FIGURES:
        words = share_words(value)
    elif name in _MONEY_FIGURES:
        words = money_words(value, currency)
    elif name.startswith(("Result", "Commission")):
        words = decimal_words(value)
    else:
        words = count_words(value)
    return words


def _pair(name: str, one: object, other: object, currency: str) -> tuple[str, str]:
    """Two values that differ. Written in full if the usual rounding would make them look the same."""
    first, second = _value_words(name, one, currency), _value_words(name, other, currency)
    numbers = data.number(one), data.number(other)
    if first == second and None not in numbers and numbers[0] != numbers[1]:
        return f"{one:.10g}", f"{other:.10g}"
    return first, second


def _trade_line(trade: Mapping[str, Any], currency: str) -> list[str]:
    """One trade that only one side has."""
    price = str(trade["price_currency"])
    return [
        str(trade["strategy"]),
        str(trade["symbol"]),
        "Short" if trade["side"] == "short" else "Long",
        count_words(trade["quantity"]),
        f"{day_words(trade['entry_day'])} at {money_words(trade['entry_price'], price)}",
        f"{day_words(trade['exit_day'])} at {money_words(trade['exit_price'], price)}",
        reason_words(trade["exit_reason"]),
        money_words(data.trade_result(trade, currency), currency),
    ]


def _trade_tables(
    first: Sequence[Mapping[str, Any]],
    second: Sequence[Mapping[str, Any]],
    different: Sequence[Mapping[str, Any]],
    names: tuple[str, str],
    currency: str,
) -> list[dict[str, Any]]:
    """The tables of the trades that differ, with a note where a long one is cut."""
    columns = ["Strategy", "Symbol", "Side", "Shares", "Entry", "Exit", "Why it closed", f"Result in {currency}"]
    found: list[dict[str, Any]] = []
    for title, trades in ((f"Only in {names[0]}", first), (f"Only in {names[1]}", second)):
        if trades:
            lines = [_trade_line(trade, currency) for trade in trades[:_MAX_TRADES_SHOWN]]
            found.append({"title": title, "columns": columns, "rows": lines, "total": len(trades)})
    if different:
        rows: list[list[Any]] = []
        for item in different[:_MAX_TRADES_SHOWN]:
            trade = item["first"]
            said = []
            for difference in item["differences"]:
                one, other = _pair(difference["name"], difference["first"], difference["second"], currency)
                said.append(f"{difference['name']}: {names[0]} {one}, {names[1]} {other}")
            rows.append(
                [
                    str(trade["strategy"]),
                    str(trade["symbol"]),
                    "Short" if trade["side"] == "short" else "Long",
                    day_words(trade["entry_day"]),
                    said,
                ]
            )
        columns = ["Strategy", "Symbol", "Side", "Entry day", "What differs"]
        found.append({"title": "In both, but different", "columns": columns, "rows": rows, "total": len(different)})
    return found


# ── Comparing ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Column:
    letter: str
    run: data.Run
    period: str


def _chosen(dashboard: Dashboard, run_ids: Sequence[str]) -> tuple[list[data.Run], str | None]:
    """The runs to compare, or why they cannot be compared. An unknown run is not found."""
    runs = [known_run(dashboard, run_id) for run_id in dict.fromkeys(run_ids)]
    if not 2 <= len(runs) <= len(_LETTERS):  # noqa: PLR2004
        return runs, f"Tick two, three or four different runs in the list of backtests. You chose {len(runs)}."
    if unfinished := [run.title for run in runs if run.status != "finished"]:
        return runs, f"Only finished runs can be compared. Not finished: {', '.join(unfinished)}."
    return runs, None


def _run_data(dashboard: Dashboard, run: data.Run, currency: str) -> RunData:
    store = backtest_store(dashboard)
    return RunData(
        run,
        store.strategies(run.run_id),
        store.symbols(run.run_id),
        store.equity(run.run_id, currency).get("", []),
        store.trades(run.run_id),
    )


@router.get("/backtests/compare")
def compare(request: Request, run: Annotated[list[str] | None, Query()] = None) -> HTMLResponse:
    """Two to four runs side by side."""
    dashboard, _ = services(request)
    currency = currency_of(dashboard)
    runs, problem = _chosen(dashboard, run or [])
    context: dict[str, Any] = {"problem": problem, "money_in": currency, "columns": []}
    if problem is None:
        found = compare_runs([_run_data(dashboard, item, currency) for item in runs], currency)
        columns = [_Column(_LETTERS[index], item, period_words(item)) for index, item in enumerate(runs)]
        cells = [figure_lines(_summary(found, index), currency) for index in range(len(runs))]
        figures = [(line[0][0], [(value, note) for _, value, note in line]) for line in zip(*cells, strict=True)]
        context.update(
            columns=columns,
            settings=[
                (row["name"], [_setting_words(row["name"], value) for value in row["values"]])
                for row in found["settings"]
            ],
            figures=figures,
            curves="/backtests/compare/curves?" + urlencode([("run", item.run_id) for item in runs]),
            trades=None,
        )
        if (trades := found["trades"]) is not None:
            period = trades["period"]
            tables = []
            if period is not None:
                tables = _trade_tables(
                    trades["only_first"], trades["only_second"], trades["different"], ("A", "B"), currency
                )
            context["trades"] = {
                "notes": trades["notes"],
                "period": None if period is None else f"{day_words(period['from'])} to {day_words(period['to'])}",
                "same": trades.get("same", 0),
                "left_out": trades["left_out"],
                "tables": tables,
            }
    return dashboard.page("backtest_compare.html", "/backtests", 200, **context)


def _summary(found: Mapping[str, Any], index: int) -> dict[str, Any]:
    return {row["key"]: row["values"][index] for row in found["figures"]}


@router.get("/backtests/compare/curves")
def compare_curves(request: Request, run: Annotated[list[str] | None, Query()] = None) -> Response:
    """The equity curves of the portfolios, each as the return since its own start."""
    dashboard, _ = services(request)
    currency = currency_of(dashboard)
    runs, problem = _chosen(dashboard, run or [])
    if problem is not None:
        raise HTTPException(status_code=404)
    store = backtest_store(dashboard)
    equity = [store.equity(item.run_id, currency).get("", []) for item in runs]
    days = sorted({str(row["day"]) for rows in equity for row in rows})
    lines = []
    for index, (item, rows) in enumerate(zip(runs, equity, strict=True)):
        if start := data.number((item.metrics.get(currency) or {}).get("start_equity")):
            name = f"{_LETTERS[index]}. {item.title}"
            if len(name) > _CHART_NAME:
                name = f"{name[: _CHART_NAME - 1]}…"
            lines.append(data.curve_series(name, days, rows, start))
    return JSONResponse({"currency": currency, "days": days, "portfolio": None, "strategies": lines, "equal": True})


# ── Reference runs ───────────────────────────────────────────────────────


def _reference_store(dashboard: Dashboard) -> ReferenceStore:
    return ReferenceStore(backtest_store(dashboard).database)


def _check_words(result: Mapping[str, Any], currency: str) -> dict[str, Any]:
    """What the last check of a run found, ready to show."""
    figures = []
    for row in result["figures"]:
        saved, today = _pair(row["name"], row["saved"], row["today"], row["currency"])
        figures.append([row["name"], row["currency"], saved, today])
    trades = result["trades"]
    counts = [
        f"{number:,} {one if number == 1 else many}"
        for number, one, many in (
            (result["signals"], "signal differs", "signals differ"),
            (result["orders"], "order differs", "orders differ"),
            (result["daily_values"], "daily value differs", "daily values differ"),
        )
        if number
    ]
    return {
        "reason": result["reason"],
        "causes": result["causes"],
        "figures": figures,
        "tables": _trade_tables(
            trades["only_saved"], trades["only_today"], trades["different"], ("saved", "today"), currency
        ),
        "counts": counts,
    }


def _reference_row(dashboard: Dashboard, item: Reference, currency: str) -> dict[str, Any]:
    run = backtest_store(dashboard).run(item.run_id)
    result = item.result
    return {
        "run_id": item.run_id,
        "title": item.run_id if run is None else run.title,
        "found": run is not None,
        "period": NONE if run is None else period_words(run),
        "note": item.note,
        "created_at": item.created_at,
        "checked_at": item.checked_at,
        "version": None if item.checked_at is None else version_words(item.checked_version),
        "outcome": None if result is None else result["outcome"],
        "words": _OUTCOMES[None if result is None else result["outcome"]],
        "check": None if result is None or result["outcome"] == "same" else _check_words(result, currency),
        "causes": [] if result is None or result["outcome"] != "same" else result["causes"],
    }


@router.get("/backtests/references")
def references(request: Request) -> HTMLResponse:
    """Every reference run with the result of its last check."""
    dashboard, _ = services(request)
    currency = currency_of(dashboard)
    problem = None
    rows: list[dict[str, Any]] = []
    try:
        rows = [_reference_row(dashboard, item, currency) for item in _reference_store(dashboard).all()]
    except _READ_PROBLEMS as exc:
        logger.warning("Reference runs cannot be read: %s", exc, extra=_DOMAIN)
        problem = f"The reference runs cannot be read: {exc}"
    return dashboard.page("backtest_references.html", "/backtests", 200, rows=rows, problem=problem)


def _not_done(dashboard: Dashboard, request: Request, status: str, message: str) -> Response:
    code = 400 if status == "refused" else 500
    return error_response(dashboard, request.headers, code, "Not done", message)


def _change(request: Request, action: str, run_id: str, function: Callable[[ReferenceStore], str]) -> Response:
    """Mark or unmark a run, and load the page again."""
    dashboard, _ = services(request)
    known_run(dashboard, run_id)

    def run() -> str:
        try:
            return function(_reference_store(dashboard))
        except sqlite3.Error as exc:
            msg = "It could not be saved. The research database may be in use or damaged."
            raise ActionRefused(msg) from exc
        except ValueError as exc:
            text = str(exc)
            raise ActionRefused(f"{text[:1].upper()}{text[1:]}.") from exc

    outcome = dashboard.actions.run(request_info(request), action, run_id, {}, run)
    if outcome.status != "done":
        return _not_done(dashboard, request, outcome.status, outcome.result)
    return Response(status_code=204, headers={"HX-Refresh": "true"})


@router.post("/backtests/{run_id}/reference")
def add_reference(request: Request, run_id: str, note: Annotated[str, Form()] = "") -> Response:
    """Keep a finished run as a reference."""

    def add(store: ReferenceStore) -> str:
        store.add(run_id, note)
        return "Kept as a reference run."

    return _change(request, "references.add", run_id, add)


@router.post("/backtests/{run_id}/reference/remove")
def remove_reference(request: Request, run_id: str) -> Response:
    """Take a run out of the reference runs."""

    def remove(store: ReferenceStore) -> str:
        if not store.remove(run_id):
            msg = "This run is not a reference run."
            raise ActionRefused(msg)
        return "No longer a reference run."

    return _change(request, "references.remove", run_id, remove)


@router.get("/backtests/references/confirm-check")
def confirm_check(request: Request) -> Response:
    """The sentence to agree to before the check is queued."""
    dashboard, _ = services(request)
    number = len(_reference_store(dashboard).all())
    which = "the reference run" if number == 1 else f"all {number:,} reference runs, one after another,"
    return dashboard.render(
        "parts/confirm.html",
        title=REFERENCE_CHECK.title,
        sentence=(
            f"Atlas repeats {which} with today's code and stored prices, and lists what differs. "
            "It waits in the queue like a backtest. The saved runs do not change."
        ),
        url="/backtests/references/check",
        values={},
        button="Queue the check",
    )


@router.post("/backtests/references/check")
def check(request: Request, confirmed: Annotated[str, Form()] = "") -> Response:
    """Queue ``research.py reference check``."""
    dashboard, queue = services(request)
    number: list[int] = []

    def add(action_id: int) -> str:
        if not _reference_store(dashboard).all():
            msg = "There is no reference run to check."
            raise ActionRefused(msg)
        arguments = [f"--config={dashboard.settings.research_config_path}", "reference", "check"]
        number.append(queue.add(REFERENCE_CHECK.name, REFERENCE_CHECK.title, arguments, action_id))
        return f"Queued as run {number[0]}."

    outcome = dashboard.actions.run_numbered(
        request_info(request), "references.check", REFERENCE_CHECK.name, {}, add, confirmed=confirmed == "yes"
    )
    if outcome.status != "done":
        return _not_done(dashboard, request, outcome.status, outcome.result)
    return Response(status_code=204, headers={"HX-Redirect": f"/runs/{number[0]}"})
