"""The page of one step (R64, R76, R96): what it found, from what ``research.py`` saved.

Nothing is judged here. Flags, marks, passes and the proposed setting are read from
the result of the step. This module only lays them out.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException

from src.core.const import NAME_PATTERN
from src.core.definitions import DefinitionStore
from src.core.research_store import ResearchStore
from src.dashboard.backtest_shared import count_words, day_words, decimal_words, services, share_words
from src.dashboard.formatting import NONE, money
from src.dashboard.step_words import (
    READ_ERRORS,
    STEP_STATES,
    STEPS,
    database_of,
    number_labels,
    state_of,
    symbol_of,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from starlette.responses import HTMLResponse

    from src.core.research_store import ResearchStep, ResearchTry
    from src.dashboard.jobs import JobQueue
    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["PAGES", "TRIES_PER_PAGE", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES: tuple[Page, ...] = ()

router = APIRouter()

TRIES_PER_PAGE = 50
_HEAT_LEVELS = 4
_LOW_EFFICIENCY = 0.5
"""Below this a walk-forward is warned about. It does not block promotion."""
_FAST_SECONDS = 2
_SLOW_SECONDS = 5


def _fit(value: float) -> str:
    """A number of a strategy as it is written."""
    return f"{value:,g}"


def _capital(text: str) -> str:
    """*text* with a capital first letter, and the rest as it is."""
    return text[:1].upper() + text[1:]


# ── The search ───────────────────────────────────────────────────────────


def _range_title(paths: Sequence[str], labels: Mapping[str, str]) -> str:
    title = labels.get(paths[0], paths[0])
    more = len(paths) - 1
    return f"{title} (and {more} more that move with it)" if more else title


def _place_of(ranges: Sequence[Mapping[str, Any]], numbers: Mapping[str, float]) -> tuple[int, ...]:
    """Which value of each range these numbers are."""
    return tuple(wanted["values"].index(numbers[wanted["paths"][0]]) for wanted in ranges)


def _heat_class(sharpe: float, largest: float) -> str:
    """A step of one hue above 0 and of another below, and a neutral one at 0."""
    if sharpe == 0 or largest <= 0:
        return "heat-0"
    level = max(1, math.ceil(min(abs(sharpe) / largest, 1) * _HEAT_LEVELS))
    return f"heat-{'p' if sharpe > 0 else 'n'}{level}"


def _marks(setting: tuple[int, ...], proposed: tuple[int, ...], best: tuple[int, ...]) -> list[str]:
    return [word for word, place in (("proposed", proposed), ("best", best)) if setting == place]


def _axis(text: str, count: int, default: int) -> int:
    return int(text) if text.isascii() and text.isdigit() and int(text) < count else default


def _heatmap(
    ranges: Sequence[Mapping[str, Any]],
    by_setting: Mapping[tuple[int, ...], ResearchTry],
    proposed: tuple[int, ...],
    best: tuple[int, ...],
    axes: tuple[int, int],
    *,
    flagged: bool,
) -> list[dict[str, Any]]:
    """The rows of the table: the second axis down, the first across, the others at the proposed setting."""
    across, down = axes
    largest = max((abs(one.sharpe) for one in by_setting.values()), default=0.0)
    rows = []
    for row in range(len(ranges[down]["values"])):
        cells: list[dict[str, Any]] = []
        for column in range(len(ranges[across]["values"])):
            place = list(proposed)
            place[across], place[down] = column, row
            setting = tuple(place)
            found = by_setting.get(setting)
            if found is None:
                cells.append({"text": NONE, "css": "heat-none", "marks": [], "near": False, "title": "Not possible"})
                continue
            near = flagged and sum(abs(a - b) for a, b in zip(setting, proposed, strict=True)) == 1
            css = _heat_class(found.sharpe, largest)
            marks = _marks(setting, proposed, best)
            cells.append(
                {
                    "text": decimal_words(found.sharpe),
                    "css": f"{css}{' heat-marked' if marks else ''}{' heat-near' if near else ''}",
                    "marks": marks,
                    "near": near,
                    "title": f"Return {share_words(found.total_return)}, {found.trades} trades",
                }
            )
        rows.append({"value": _fit(ranges[down]["values"][row]), "cells": cells})
    return rows


def _line_chart(
    values: Sequence[float],
    by_setting: Mapping[tuple[int, ...], ResearchTry],
    proposed: tuple[int, ...],
    best: tuple[int, ...],
) -> dict[str, Any]:
    """The points of the Sharpe ratio over one range, in the units of the drawing."""
    width, height, left, right, top, bottom = 420, 220, 44, 24, 28, 30
    found = [(index, by_setting.get((index,))) for index in range(len(values))]
    sharpes = [one.sharpe for _, one in found if one is not None]
    low, high = min([0.0, *sharpes]), max([0.0, *sharpes])
    span = (high - low) or 1.0
    reach = (values[-1] - values[0]) or 1.0

    def x(value: float) -> float:
        return round(left + (value - values[0]) / reach * (width - left - right), 1)

    def y(sharpe: float) -> float:
        return round(top + (high - sharpe) / span * (height - top - bottom), 1)

    points = [
        {
            "x": x(values[index]),
            "y": y(one.sharpe),
            "marks": _marks((index,), proposed, best),
            "title": f"{_fit(values[index])}: Sharpe {decimal_words(one.sharpe)}",
        }
        for index, one in found
        if one is not None
    ]
    return {
        "width": width,
        "height": height,
        "left": left,
        "right": width - right,
        "zero": y(0.0),
        "points": points,
        "line": " ".join(f"{point['x']},{point['y']}" for point in points),
        "ticks": [(y(value), decimal_words(value)) for value in dict.fromkeys((high, 0.0, low))],
        "ends": [(x(values[0]), _fit(values[0])), (x(values[-1]), _fit(values[-1]))],
    }


def _search(store: ResearchStore, step: ResearchStep, query: Mapping[str, str]) -> dict[str, Any]:
    result = step.result
    assert result is not None
    ranges = result["ranges"]
    labels = number_labels(step.parameters)
    tries = store.tries(step.step_id)
    by_setting = {one.setting: one for one in tries}
    proposed = _place_of(ranges, result["proposed"]["numbers"])
    best = _place_of(ranges, result["best"]["numbers"])
    titles = [_range_title(wanted["paths"], labels) for wanted in ranges]
    context: dict[str, Any] = {
        "result": result,
        "titles": titles,
        "flags": result["flags"],
        "at_edge": result["at_edge"],
        "proposed_words": [f"{title}: {_fit(ranges[n]['values'][proposed[n]])}" for n, title in enumerate(titles)],
        "version_saved": result["version"],
        "proposed_sharpe": decimal_words(result["proposed"]["sharpe"]),
        "neighbours": decimal_words(result["neighbours"]),
        "combinations": f"{result['combinations']:,}",
        "left_out": result["left_out"],
        "chart": None,
        "heat": None,
        "axes": None,
    }
    if len(ranges) == 1:
        values = ranges[0]["values"]
        context["chart"] = _line_chart(values, by_setting, proposed, best)
        context["line_rows"] = [
            [
                _fit(value) + "".join(f" ({word})" for word in _marks((index,), proposed, best)),
                decimal_words(found.sharpe) if found else "Not possible",
                share_words(found.total_return) if found else NONE,
                str(found.trades) if found else NONE,
            ]
            for index, value in enumerate(values)
            for found in (by_setting.get((index,)),)
        ]
    else:
        across = _axis(query.get("x", ""), len(ranges), 0)
        down = _axis(query.get("y", ""), len(ranges), 1)
        if across == down:
            down = 0 if across else 1
        context["axes"] = (across, down)
        context["columns"] = [_fit(value) for value in ranges[across]["values"]]
        context["heat"] = _heatmap(ranges, by_setting, proposed, best, (across, down), flagged=bool(result["flags"]))
        context["fixed"] = [
            f"{title}: {_fit(ranges[n]['values'][proposed[n]])}"
            for n, title in enumerate(titles)
            if n not in (across, down)
        ]

    ordered = sorted(tries, key=lambda one: (-one.neighbourhood, -one.sharpe, one.number))
    pages = max(math.ceil(len(ordered) / TRIES_PER_PAGE), 1)
    text = query.get("page", "")
    page = min(int(text), pages) if text.isascii() and text.isdigit() and 0 < int(text) < 10**6 else 1
    keep = {key: query[key] for key in ("x", "y") if key in query}

    def link(target: int) -> str:
        return f"/steps/{step.step_id}?{urlencode({**keep, 'page': target})}#tries"

    context.update(
        tries=[
            [
                *(_fit(one.numbers[wanted["paths"][0]]) for wanted in ranges),
                decimal_words(one.neighbourhood),
                decimal_words(one.sharpe),
                share_words(one.total_return),
                share_words(one.max_drawdown),
                str(one.trades),
                ", ".join(_marks(one.setting, proposed, best)),
            ]
            for one in ordered[(page - 1) * TRIES_PER_PAGE : page * TRIES_PER_PAGE]
        ],
        tries_columns=[*titles, "Neighbourhood", "Sharpe", "Return", "Largest fall", "Trades", "Mark"],
        page=page,
        pages=pages,
        previous=link(page - 1) if page > 1 else None,
        following=link(page + 1) if page < pages else None,
    )
    return context


# ── The other steps ──────────────────────────────────────────────────────


def _walk_forward(step: ResearchStep) -> dict[str, Any]:
    result = step.result
    assert result is not None
    windows = result["windows"]
    labels = number_labels(step.parameters)
    paths = list(dict.fromkeys(path for window in windows for path in window["numbers"]))
    rows = []
    before: Mapping[str, float] | None = None
    for number, window in enumerate(windows, start=1):
        numbers = window["numbers"]
        rows.append(
            {
                "number": number,
                "tuned": (day_words(window["tune_from"]), day_words(window["tune_to"])),
                "tested": (day_words(window["test_from"]), day_words(window["test_to"])),
                "numbers": [
                    (
                        _fit(numbers[path]) if path in numbers else NONE,
                        before is not None and before.get(path) != numbers.get(path),
                    )
                    for path in paths
                ],
                "tuning_sharpe": decimal_words(window["tuning_sharpe"]),
                "sharpe": decimal_words(window["sharpe"]),
                "total_return": share_words(window["total_return"]),
                "max_drawdown": share_words(window["max_drawdown"]),
                "trades": window["trades"],
                "flags": _capital("; ".join(window["flags"])),
            }
        )
        before = numbers
    overall = result["overall"]
    efficiency = overall["efficiency"]
    return {
        "rows": rows,
        "number_titles": [labels.get(path, path) for path in paths],
        "total_return": share_words(overall["total_return"]),
        "sharpe": decimal_words(overall["sharpe"]),
        "trades": overall["trades"],
        "efficiency": decimal_words(efficiency),
        "low_efficiency": efficiency is not None and efficiency < _LOW_EFFICIENCY,
    }


def _check(step: ResearchStep) -> dict[str, Any]:
    result = step.result
    assert result is not None
    turnover = result["turnover"]
    return {
        "passed": result["passed"],
        "score": "Not known" if result["score"] is None else share_words(result["score"]),
        "mark": share_words(result["mark"]),
        "trades": result["trades"],
        "versions": result["versions"],
        "unseen_from": day_words(result["unseen_from"]),
        "unseen_return": share_words(result["unseen_return"]),
        "turnover": None if turnover is None else f"{turnover:.1f} times a year",
        "reasons": result["reasons"],
    }


_FIGURES = (
    ("total_return", "Return", share_words),
    ("sharpe", "Sharpe ratio", decimal_words),
    ("max_drawdown", "Largest fall", share_words),
    ("trades", "Trades", count_words),
)


def _costs(step: ResearchStep) -> dict[str, Any]:
    result = step.result
    assert result is not None
    usual, doubled = result["usual"], result["doubled"]
    return {
        "rows": [(label, words(usual[key]), words(doubled[key])) for key, label, words in _FIGURES],
        "loses": doubled["total_return"] < 0,
    }


def _stress(step: ResearchStep) -> dict[str, Any]:
    result = step.result
    assert result is not None
    rows = []
    for one in result["periods"]:
        tested = one["state"] == "tested"
        state = {"tested": "Tested", "no_prices": "No prices", "kept_aside": "Kept aside"}.get(
            one["state"], one["state"]
        )
        rows.append(
            {
                "name": one["name"],
                "days": f"{day_words(one['start'])} to {day_words(one['end'])}",
                "required": "Yes" if one["required"] else "No",
                "tested": tested,
                "state": state,
                "text": _capital(one.get("text") or ""),
                "figures": [
                    share_words(one["total_return"]),
                    share_words(one.get("holding_return")),
                    decimal_words(one["sharpe"]),
                    share_words(one["max_drawdown"]),
                    share_words(one["lowest_equity"]),
                    count_words(one["trades"]),
                ]
                if tested
                else [],
            }
        )
    return {"rows": rows, "passed": result["passed"], "reasons": result["reasons"]}


def _monte_carlo(dashboard: Dashboard, step: ResearchStep) -> dict[str, Any]:
    result = step.result
    assert result is not None
    research = dashboard.settings.research
    weight = research.capital.strategy_weights.get(step.strategy)
    capital = None if weight is None else weight * research.risk.initial_equity

    def fall(share: float | None) -> str:
        text = share_words(share)
        if capital is None or share is None:
            return text
        return f"{text}, about {money(share * capital, research.risk.base_currency)}"

    return {
        "days": count_words(result["days"]),
        "unseen": bool(result["unseen"]),
        "falls": [(share_words(one["fall"]), share_words(one["chance"])) for one in result["falls"]],
        "fall_5": fall(result["fall_of_1_in_5"]),
        "fall_100": fall(result["fall_of_1_in_100"]),
        "worst": share_words(result["return_worst_5"]),
        "middle": share_words(result["return_middle"]),
        "best": share_words(result["return_best_5"]),
        "loss": share_words(result["chance_of_loss"]),
        "capital": None if capital is None else money(capital, research.risk.base_currency),
        "weight": None if weight is None else share_words(weight),
    }


def _correlation(dashboard: Dashboard, step: ResearchStep) -> dict[str, Any]:
    result = step.result
    assert result is not None
    built = {item.name for item in DefinitionStore(database_of(dashboard)).newest()}
    states = {
        "measured": "Measured",
        "not_enough_days": "Not enough shared days",
        "no_variation": "One of them did not move",
    }
    rows = []
    warnings = []
    for other in result["others"]:
        name = other["strategy"]
        rows.append(
            {
                "name": name,
                "url": f"/strategies/{name}/steps" if name in built and NAME_PATTERN.fullmatch(name) else None,
                "version": NONE if other["version"] is None else other["version"],
                "trading": "Yes" if other["trading"] else "No",
                "state": states.get(other["state"], other["state"]),
                "count": f"{count_words(other['count'])} {other['unit']}",
                "correlation": decimal_words(other["correlation"]),
                "score": share_words(other["score"]),
                "high": bool(other["high"]),
            }
        )
        if other["high"]:
            better = f" The one with the higher score is {other['better']}." if other["better"] else ""
            warnings.append(f"{step.strategy} and {name} are very alike.{better}")
    return {"rows": rows, "warnings": warnings, "score": share_words(result["score"])}


# ── The page ─────────────────────────────────────────────────────────────


def _context(dashboard: Dashboard, queue: JobQueue, step_id: str, query: Mapping[str, str]) -> dict[str, Any]:
    store = ResearchStore(database_of(dashboard))
    try:
        step = store.get(step_id)
    except READ_ERRORS as exc:
        logger.warning("Research step %s cannot be read: %s", step_id, exc, extra=_DOMAIN)
        return {"step": None, "title": "Step", "interval": None}
    if step is None:
        raise HTTPException(404)
    state, job = state_of(queue, step)
    words = STEPS.get(step.step)
    interval = None
    if step.status == "running" and state != "failed":
        interval = _FAST_SECONDS if state == "running" else _SLOW_SECONDS
    context: dict[str, Any] = {
        "step": step,
        "step_id": step.step_id,
        "title": words.title if words else step.step,
        "help": words.help if words else "",
        "state": STEP_STATES.get(state, state),
        "status": state.partition(",")[0],
        "job": job,
        "percent": None if step.progress is None else math.floor(step.progress * 100),
        "interval": interval,
        "symbol": symbol_of(step.parameters, step.symbol),
        "days": f"{day_words(step.first_day)} to {day_words(step.last_day)}"
        if step.first_day
        else f"From {day_words(step.start)}",
        "provider": "IBKR" if step.provider == "ibkr" else step.provider,
        "built": step.version is not None,
        "kind": None,
        "data": None,
    }
    context["error"] = step.error if step.status in {"failed", "stopped"} else None
    if step.status != "finished" or step.result is None:
        return context
    try:
        context["data"] = _data(dashboard, store, step, query)
        context["kind"] = step.step if context["data"] is not None else None
    except READ_ERRORS as exc:
        logger.warning("The result of step %s cannot be shown: %r", step_id, exc, extra=_DOMAIN)
        context["broken"] = True
    return context


def _data(
    dashboard: Dashboard, store: ResearchStore, step: ResearchStep, query: Mapping[str, str]
) -> dict[str, Any] | None:
    """What the part of this kind of step shows. ``None`` for a kind that this version does not know."""
    builders: dict[str, Callable[[], dict[str, Any]]] = {
        "search": lambda: _search(store, step, query),
        "walk_forward": lambda: _walk_forward(step),
        "check": lambda: _check(step),
        "costs": lambda: _costs(step),
        "stress": lambda: _stress(step),
        "monte_carlo": lambda: _monte_carlo(dashboard, step),
        "correlation": lambda: _correlation(dashboard, step),
    }
    build = builders.get(step.step)
    return None if build is None else build()


@router.get("/steps/{step_id}")
def step_page(request: Request, step_id: str) -> HTMLResponse:
    """One step, from what is stored."""
    dashboard, queue = services(request)
    context = _context(dashboard, queue, step_id, dict(request.query_params))
    return dashboard.page("step.html", "/strategies", 200, **context)


@router.get("/parts/steps/{step_id}")
def step_part(request: Request, step_id: str) -> HTMLResponse:
    """The same, without the layout, for the refresh."""
    dashboard, queue = services(request)
    context = _context(dashboard, queue, step_id, dict(request.query_params))
    return dashboard.render("parts/step.html", 200, **context)
