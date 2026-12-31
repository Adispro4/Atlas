"""What the pages of the research steps share: the words for the user, and what is read for them.

Every figure comes from ``ResearchStore``, as ``research.py`` saved it. No page judges a result itself.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException

from src.core.const import NAME_PATTERN
from src.core.definitions import DefinitionStore
from src.core.research_store import ResearchStore
from src.dashboard.backtest_shared import decimal_words, share_words
from src.dashboard.jobs import RESEARCH_CYCLE, RESEARCH_STEP, command_of
from src.dashboard.store import backtest_run_status
from src.strategy.ranges import numbers_of


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from src.core.definitions import StoredDefinition
    from src.core.research_store import ResearchStep
    from src.dashboard.jobs import Job, JobQueue
    from src.dashboard.rendering import Dashboard
    from src.strategy.ranges import NumberField


__all__: list[str] = [
    "READ_ERRORS",
    "STEPS",
    "STEP_STATES",
    "UNTIL",
    "StepWords",
    "built_versions",
    "check_of_run",
    "database_of",
    "doubled_costs",
    "number_labels",
    "number_places",
    "promotable",
    "result_line",
    "state_of",
    "symbol_of",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

READ_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, KeyError)
"""What a database that is locked, broken or written by hand can raise when it is read."""


@dataclass(frozen=True)
class StepWords:
    """A kind of step as the user reads it."""

    title: str
    help: str
    command: str
    """The word of ``research.py step``."""


STEPS: dict[str, StepWords] = {
    "search": StepWords(
        "Search over ranges",
        "Tries many values for your numbers and shows which work well, and whether that could be luck.",
        "search",
    ),
    "walk_forward": StepWords(
        "Walk-forward",
        "Chooses the numbers on one stretch of the past and tests them on the next, again and again.",
        "walk-forward",
    ),
    "check": StepWords(
        "Check on unseen data",
        "Tests the strategy once on days that were kept aside until now, which shows whether it holds up.",
        "check",
    ),
    "costs": StepWords(
        "Doubled costs",
        "Repeats the test with every fee and the slippage doubled, to see how much the result depends on low costs.",
        "costs",
    ),
    "stress": StepWords(
        "Stress periods",
        "Tests the strategy in bad times of the past, such as a crash.",
        "stress",
    ),
    "monte_carlo": StepWords(
        "Likely year",
        "Mixes the days of the test into many possible years, to show how bad and how good a year can be.",
        "monte-carlo",
    ),
    "correlation": StepWords(
        "Likeness to other strategies",
        "Shows whether your strategies win and lose on the same days, which would make them one large bet.",
        "correlation",
    ),
}

UNTIL: tuple[tuple[str, str], ...] = (
    ("", "the end"),
    ("search", STEPS["search"].title),
    ("backtest", "Backtest"),
    ("walk-forward", STEPS["walk_forward"].title),
    ("check", STEPS["check"].title),
    ("costs", STEPS["costs"].title),
    ("stress", STEPS["stress"].title),
    ("monte-carlo", STEPS["monte_carlo"].title),
    ("correlation", STEPS["correlation"].title),
)
"""The values of ``research.py cycle --until``, with words. Empty runs to the end."""

STEP_STATES = {
    "running": "Running",
    "finished": "Finished",
    "failed": "Failed",
    "stopped": "Stopped",
    "unknown, started outside the dashboard": "Unknown, started outside the dashboard",
}


def database_of(dashboard: Dashboard) -> Path:
    return Path(dashboard.settings.research.storage.strategy_registry_db).resolve()


def built_versions(dashboard: Dashboard, name: str) -> list[StoredDefinition]:
    """Every version of a built strategy that is not deleted, the newest first. 404 without one."""
    if not NAME_PATTERN.fullmatch(name):
        raise HTTPException(404)
    versions = DefinitionStore(database_of(dashboard)).versions(name)
    if not versions or versions[0].deleted_at is not None:
        raise HTTPException(404)
    return versions


def symbol_of(parameters: Mapping[str, Any], symbol: str) -> str:
    """A symbol of the strategy, which says on which exchange it trades."""
    symbols = parameters.get("symbols")
    return str(symbols[0]) if isinstance(symbols, list | tuple) and symbols else symbol


def number_places(numbers: Sequence[NumberField]) -> dict[str, str]:
    """Where each number is, by path, without the value that the searched version has there.

    ``where`` ends in the component around the number with its value, as in ``Long, Stop-loss: 5%``.
    That value reads wrongly beside other values, so it is left out, unless two numbers
    with the same title could then not be told apart.
    """
    short = {item.path: item.where.split(": ", 1)[0] for item in numbers}
    shared = Counter((short[item.path], item.title) for item in numbers)
    return {
        item.path: short[item.path] if shared[short[item.path], item.title] == 1 else item.where for item in numbers
    }


def number_labels(parameters: Mapping[str, Any]) -> dict[str, str]:
    """The numbers of a definition in words, by path. Empty for a strategy written as code."""
    try:
        numbers = numbers_of(dict(parameters))
    except ValueError:
        return {}
    places = number_places(numbers)
    return {item.path: f"{places[item.path]}, {item.title}" if places[item.path] else item.title for item in numbers}


# ── Jobs and states ──────────────────────────────────────────────────────


def _jobs_of(queue: JobQueue, strategy: str) -> list[Job]:
    """Waiting and running research jobs of this strategy, the newest first."""
    found = []
    for job in (*queue.active(), *queue.queued()):
        words = command_of(job.arguments)
        if job.kind == RESEARCH_CYCLE.name:
            name = words[1:2]
        elif job.kind == RESEARCH_STEP.name:
            name = words[2:3]
        else:
            continue
        if name == [strategy]:
            found.append(job)
    return sorted(found, key=lambda job: job.id, reverse=True)


def state_of(queue: JobQueue, step: ResearchStep) -> tuple[str, Job | None]:
    """The true state of a step, and the job that runs it, if one of ours does (R8)."""
    if step.status != "running":
        return step.status, None
    status = queue.status_of_run(step.step_id)
    if status is not None:
        job = next((one for one in queue.active() if one.run_id == step.step_id), None)
        return backtest_run_status(step.status, status), job
    # The events of a full cycle may name another of its steps.
    running = next((one for one in _jobs_of(queue, step.strategy) if one.status in ("running", "stopping")), None)
    return backtest_run_status(step.status, None if running is None else running.status), running


def research_job_status(queue: JobQueue, strategies: Sequence[str]) -> str | None:
    """The status of a research job that runs for one of these strategies, for the backtest that it makes."""
    for name in strategies:
        for job in _jobs_of(queue, name):
            if job.status in ("running", "stopping"):
                return job.status
    return None


# ── One line of result ───────────────────────────────────────────────────


def result_line(step: ResearchStep) -> str:
    """What the step found, in one line. Empty without a result."""
    result = step.result
    if result is None:
        return ""
    line = _LINES.get(step.step)
    try:
        return "" if line is None else line(result)
    except READ_ERRORS:
        return "The result cannot be read."


def _search_line(result: Mapping[str, Any]) -> str:
    luck = "Looks like luck. " if result["flags"] else ""
    saved = f" Saved as version {result['version']}." if result["version"] is not None else ""
    sharpe = decimal_words(result["proposed"]["sharpe"])
    return f"{luck}{result['combinations']:,} tried, proposed Sharpe {sharpe}.{saved}"


def _walk_forward_line(result: Mapping[str, Any]) -> str:
    overall = result["overall"]
    return (
        f"Return {share_words(overall['total_return'])}, Sharpe {decimal_words(overall['sharpe'])}, "
        f"efficiency {decimal_words(overall['efficiency'])}."
    )


def _check_line(result: Mapping[str, Any]) -> str:
    score = "not known" if result["score"] is None else share_words(result["score"])
    word = "Passed" if result["passed"] else "Not passed"
    return f"{word}. Score {score}, mark {share_words(result['mark'])}."


def _costs_line(result: Mapping[str, Any]) -> str:
    return (
        f"Return {share_words(result['usual']['total_return'])}, with doubled costs "
        f"{share_words(result['doubled']['total_return'])}."
    )


def _stress_line(result: Mapping[str, Any]) -> str:
    word = "Passed" if result["passed"] else "Not passed"
    tested = sum(one["state"] == "tested" for one in result["periods"])
    return f"{word}. {tested} of {len(result['periods'])} periods tested."


def _monte_carlo_line(result: Mapping[str, Any]) -> str:
    return (
        f"1 year in 5 falls by {share_words(result['fall_of_1_in_5'])} or more. "
        f"Chance of a loss {share_words(result['chance_of_loss'])}."
    )


def _correlation_line(result: Mapping[str, Any]) -> str:
    high = sum(bool(one["high"]) for one in result["others"])
    return f"Compared with {len(result['others'])}, {high} very alike."


_LINES: dict[str, Callable[[Mapping[str, Any]], str]] = {
    "search": _search_line,
    "walk_forward": _walk_forward_line,
    "check": _check_line,
    "costs": _costs_line,
    "stress": _stress_line,
    "monte_carlo": _monte_carlo_line,
    "correlation": _correlation_line,
}


# ── The page of a backtest ───────────────────────────────────────────────


def check_of_run(dashboard: Dashboard, run_id: str, strategies: Sequence[str]) -> dict[str, str] | None:
    """The check that made this run, for a line on the page of the run."""
    try:
        steps = ResearchStore(database_of(dashboard)).steps(*strategies) if strategies else []
    except READ_ERRORS as exc:
        logger.warning("Research steps cannot be read: %s", exc, extra=_DOMAIN)
        return None
    step = next((one for one in steps if one.step == "check" and one.run_id == run_id), None)
    if step is None:
        return None
    return {
        "url": f"/steps/{step.step_id}",
        "text": result_line(step) or f"{STEP_STATES.get(step.status, step.status)}.",
    }


@dataclass(frozen=True)
class Promotable:
    """What the page of a finished run says about promoting one of its strategies (R15)."""

    name: str
    built: bool
    """Whether it has a page of steps."""
    missing: str
    """Why its page offers no Promote button, empty if it does."""


def promotable(dashboard: Dashboard, run_id: str, strategies: Sequence[str]) -> list[Promotable]:
    """Only the run of a finished check that passed is offered. ``research.py promote`` decides."""
    found = []
    try:
        store = ResearchStore(database_of(dashboard))
        definitions = DefinitionStore(database_of(dashboard))
        for name in strategies:
            if not NAME_PATTERN.fullmatch(name):
                continue
            check = next(
                (one for one in store.steps(name) if one.step == "check" and one.run_id == run_id),
                None,
            )
            if check is None or check.status != "finished" or check.result is None:
                missing = "only the run of a finished check on unseen data can be promoted"
            elif not check.result["passed"]:
                missing = "its check on unseen data did not pass"
            else:
                missing = ""
            versions = definitions.versions(name)
            found.append(Promotable(name, bool(versions) and versions[0].deleted_at is None, missing))
    except READ_ERRORS as exc:
        logger.warning("Research steps cannot be read: %s", exc, extra=_DOMAIN)
        return []
    return found


def doubled_costs(dashboard: Dashboard, queue: JobQueue, run_id: str, name: str, version: object) -> dict[str, Any]:
    """What the card "With doubled costs" of a run of one strategy shows (R87)."""
    card: dict[str, Any] = {"name": name, "version": None, "rows": [], "url": None, "job": None, "warning": False}
    card["deleted"] = False
    try:
        steps = ResearchStore(database_of(dashboard)).steps(name)
        stored = None
        if isinstance(version, int) and NAME_PATTERN.fullmatch(name):
            stored = DefinitionStore(database_of(dashboard)).get(name)
        for step in steps:
            result = step.result
            if step.step != "costs" or step.status != "finished" or result is None or result["source_run"] != run_id:
                continue
            usual, doubled = result["usual"], result["doubled"]
            card["rows"] = [
                (label, words(usual[key]), words(doubled[key]))
                for key, label, words in (
                    ("total_return", "Return", share_words),
                    ("sharpe", "Sharpe ratio", decimal_words),
                    ("max_drawdown", "Largest fall", share_words),
                    ("trades", "Trades", str),
                )
            ]
            card["url"] = f"/steps/{step.step_id}"
            card["warning"] = doubled["total_return"] < 0
            return card
    except READ_ERRORS as exc:
        logger.warning("The doubled costs cannot be read: %s", exc, extra=_DOMAIN)
        return card
    waiting = next(
        (job for job in _jobs_of(queue, name) if f"--run={run_id}" in job.arguments and "costs" in job.arguments),
        None,
    )
    card["job"] = None if waiting is None else waiting.id
    if stored is not None:
        card["version"] = version
    else:
        card["deleted"] = isinstance(version, int)
    return card
