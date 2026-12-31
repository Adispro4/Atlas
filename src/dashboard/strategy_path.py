"""Where each built strategy stands on the way from idea to live, as ``research.py path`` says it (R69, R74).

The dashboard judges nothing itself. It runs the command in a short process of its
own, keeps the answer in memory until something that could change it has changed,
and turns it into what the pages show.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.concurrency import run_in_threadpool

from src.core.const import NAME_PATTERN
from src.dashboard.backtest_shared import day_words
from src.dashboard.formatting import NONE
from src.dashboard.preview_routes import short_research
from src.dashboard.step_words import STEPS, database_of


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.dashboard.rendering import Dashboard


__all__: list[str] = [
    "Criteria",
    "PathAnswer",
    "PathCache",
    "StrategyPath",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_SOURCES = Path(__file__).resolve().parents[1]
"""A change of a source file in ``src/`` can change the answer."""
_WHAT = "overview of the strategies"
_WAIT_SECONDS = 65.0
"""How long to wait for the command of a page that was closed, which may run for 60 seconds."""
_RETRY_SECONDS = 0.25
_UNREADABLE = (
    "The answer of the overview of the strategies could not be read. The log of the dashboard has the details."
)
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# State of a strategy: the words and a shape, so that it does not depend on colour.
_STATES: dict[str, tuple[str, str]] = {
    "draft": ("Draft", "\u25cb"),
    "tested": ("Tested", "\u25d0"),
    "ready": ("Ready", "\u25cf"),
    "on_paper": ("On paper", "\u25b7"),
    "live": ("Live", "\u25b6"),
    "set_aside": ("Set aside", "\u2715"),
}
_STEP_TITLES = {
    "build": "Build",
    "backtest": "Backtest",
    "search": "Search and walk-forward",
    "check": "Check on unseen data",
    "robustness": "Robustness",
    "promote": "Promote to paper",
    "paper": "Paper trading",
    "promote_live": "Promote to live",
    "drift": "Drift check",
}
_STEP_STATES: dict[str, tuple[str, str]] = {
    "done": ("Done", "\u2713"),
    "failed": ("Failed", "\u2715"),
    "next": ("Next", "\u2192"),
    "open": ("Not yet", "\u25cb"),
    "outdated": ("Out of date", "\u21bb"),
}
_LEVELS = {"paper": "Paper", "live": "Live"}
_START_ACTIONS = ("walk_forward", "check", "costs", "stress", "monte_carlo", "correlation")
_ACTIONS = ("idea", "backtest", "search", *_START_ACTIONS, "promote", "new_version", "wait")


@dataclass(frozen=True)
class Link:
    url: str
    label: str


@dataclass(frozen=True)
class Criterion:
    text: str
    value: str | None
    mark: str | None
    passed: bool | None
    required: bool

    @property
    def word(self) -> str:
        if self.passed is None:
            return "Not known" if self.value is None else "Result"
        return "Met" if self.passed else "Not met"

    @property
    def shape(self) -> str:
        if self.passed is None:
            return "?" if self.value is None else "\u2013"
        return "\u2713" if self.passed else "\u2715"


@dataclass(frozen=True)
class Step:
    key: str
    title: str
    state: str
    word: str
    shape: str
    criteria: list[Criterion]
    text: str
    link: Link | None


@dataclass(frozen=True)
class Reason:
    text: str
    day: str
    by: str
    can_take_back: bool


@dataclass(frozen=True)
class ReleaseView:
    name: str
    level: str
    since: str
    same_form: bool
    no_entries: str | None
    retired: str | None
    """The day on which it was retired, ``None`` while it is in use."""
    retired_reason: str | None


@dataclass(frozen=True)
class Next:
    action: str
    text: str
    url: str | None
    """Where the list of strategies links to. ``None`` if there is nothing to do."""
    button: str | None
    """The label of the one button on the page of the steps, if there is one."""
    start: str | None
    """The step that the button starts, as ``/strategies/{name}/steps/start`` takes it."""


@dataclass(frozen=True)
class StrategyPath:
    """One strategy of the answer. With a ``problem`` the rest is empty."""

    name: str
    problem: str | None
    version: int | None = None
    versions_tested: int = 0
    state: str = ""
    word: str = "Not known"
    shape: str = "?"
    reason: Reason | None = None
    releases: tuple[ReleaseView, ...] = ()
    steps: tuple[Step, ...] = ()
    next: Next | None = None
    promote_command: str | None = None

    @property
    def newest_version(self) -> str:
        """Whether the newest version is untested, tested, or what a release trades (R17)."""
        in_use = [item for item in self.releases if item.retired is None]
        # A release that is on paper and live has one name.
        if same := list(dict.fromkeys(item.name for item in in_use if item.same_form)):
            return f"The same as release {', '.join(same)}"
        tested = "Tested" if self.state in ("tested", "ready") else "Untested"
        if changed := list(dict.fromkeys(item.name for item in in_use if not item.same_form)):
            return f"{tested}, changed since release {', '.join(changed)}"
        return tested


@dataclass(frozen=True)
class CriterionToday:
    text: str
    value: str


@dataclass(frozen=True)
class CriteriaChange:
    at: str
    text: str
    old: str | None
    """``None`` for a mark that was not there before."""
    new: str | None
    """``None`` for a mark that is no longer there."""


@dataclass(frozen=True)
class Criteria:
    today: tuple[CriterionToday, ...]
    changes: tuple[CriteriaChange, ...]


@dataclass(frozen=True)
class PathAnswer:
    """What the pages show. With a ``problem`` there is nothing else."""

    problem: str | None
    strategies: Mapping[str, StrategyPath]
    criteria: Criteria | None


def _failed(problem: str) -> PathAnswer:
    return PathAnswer(problem, {}, None)


# ── Reading the answer ───────────────────────────────────────────────────


def _value_words(value: object) -> str:
    """A mark of the config as it is written."""
    if value is None:
        return NONE
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, dict):
        return ", ".join(f"{key} {_value_words(item)}" for key, item in value.items())
    if isinstance(value, list):
        return "; ".join(_value_words(item) for item in value) or NONE
    return str(value)


def _optional_value(value: object) -> str | None:
    return None if value is None else _value_words(value)


def _link(found: Mapping[str, Any] | None) -> Link | None:
    if found is None:
        return None
    kind, number = found["kind"], str(found["id"])
    if kind not in ("run", "step") or not _ID.fullmatch(number):
        msg = f"not a link: {found!r}"
        raise ValueError(msg)
    if kind == "run":
        return Link(f"/backtests/{number}", "Open the run")
    return Link(f"/steps/{number}", "Open the step")


def _optional_text(value: object) -> str | None:
    return None if value is None else str(value)


def _criterion(found: Mapping[str, Any]) -> Criterion:
    passed = found["passed"]
    if passed is not None and not isinstance(passed, bool):
        msg = f"passed is not true, false or null: {passed!r}"
        raise TypeError(msg)
    return Criterion(
        str(found["text"]),
        _optional_text(found["value"]),
        _optional_text(found["mark"]),
        passed,
        bool(found["required"]),
    )


def _step(found: Mapping[str, Any]) -> Step:
    key, state = found["step"], found["state"]
    word, shape = _STEP_STATES[state]
    return Step(
        key=key,
        title=_STEP_TITLES[key],
        state=state,
        word=word,
        shape=shape,
        criteria=[_criterion(item) for item in found["criteria"]],
        text=str(found["text"] or ""),
        link=_link(found["link"]),
    )


def _next(name: str, found: Mapping[str, Any]) -> Next:
    action, text = found["action"], str(found["text"])
    if action not in _ACTIONS:
        msg = f"unknown next action {action!r}"
        raise ValueError(msg)
    steps = f"/strategies/{name}/steps"
    url: str | None = steps
    button: str | None = None
    start: str | None = None
    if action == "idea":
        url, button = f"/strategies/{name}", "Open the builder"
    elif action == "new_version":
        url, button = f"/strategies/{name}", "Change the strategy"
    elif action == "backtest":
        url, button = f"/backtests/new?strategy={name}", "New backtest\u2026"
    elif action == "search":
        url, button = f"/strategies/{name}/search", f"{STEPS['search'].title}\u2026"
    elif action in _START_ACTIONS:
        button = f"Start: {STEPS[action].title}" + ("\u2026" if action == "check" else "")
        start = action
    elif action == "wait":
        url = None
    return Next(action, text, url, button, start)


def _reason(found: Mapping[str, Any] | None) -> Reason | None:
    if found is None:
        return None
    by = str(found["by"])
    return Reason(
        str(found["text"]),
        day_words(str(found["at"])),
        "the check on unseen data" if by == "check" else by,
        bool(found["can_take_back"]),
    )


def _release(found: Mapping[str, Any]) -> ReleaseView:
    level = str(found["level"])
    return ReleaseView(
        name=str(found["name"]),
        level=_LEVELS.get(level, level),
        since=day_words(str(found["since"])),
        same_form=bool(found["same_form"]),
        no_entries=_optional_text(found["no_entries"]),
        retired=None if found["retired_at"] is None else day_words(str(found["retired_at"])),
        retired_reason=_optional_text(found["retired_reason"]),
    )


def _check_run(steps: Sequence[Step]) -> str | None:
    """The run of the check on unseen data, which is the one that can be promoted."""
    return next(
        (step.link.url.rsplit("/", 1)[1] for step in steps if step.key == "check" and step.link is not None
         and step.link.url.startswith("/backtests/")),
        None,
    )  # fmt: skip


def _with_go_live(steps: tuple[Step, ...], releases: Sequence[ReleaseView]) -> tuple[Step, ...]:
    """The step to live leads to the page of the release that is on paper, of this version if there is one."""
    on_paper = sorted(
        (
            item
            for item in releases
            if item.level == _LEVELS["paper"] and item.retired is None and NAME_PATTERN.fullmatch(item.name)
        ),
        key=lambda item: not item.same_form,
    )
    if not on_paper:
        return steps
    link = Link(f"/releases/{on_paper[0].name}/go-live", "Open Promote to live")
    return tuple(replace(step, link=link) if step.key == "promote_live" else step for step in steps)


def _strategy(found: Mapping[str, Any]) -> StrategyPath:
    name = str(found["strategy"])
    if found.get("problem"):
        return StrategyPath(name, str(found["problem"]))
    state = found["state"]
    word, shape = _STATES[state]
    steps = tuple(_step(item) for item in found["steps"])
    following = _next(name, found["next"])
    run = _check_run(steps)
    command = None
    if following.action == "promote":
        command = f"research.py promote --run {run or 'ID'} --strategy {name}"
        if run is not None:
            following = replace(following, url=f"/promote?run={run}&strategy={name}", button="Promote\u2026")
    releases = tuple(_release(item) for item in found["releases"])
    return StrategyPath(
        name=name,
        problem=None,
        version=int(found["version"]),
        versions_tested=int(found["versions_tested"]),
        state=state,
        word=word,
        shape=shape,
        reason=_reason(found["reason"]),
        releases=releases,
        steps=_with_go_live(steps, releases),
        next=following,
        promote_command=command,
    )


def _criteria(found: Mapping[str, Any]) -> Criteria:
    return Criteria(
        tuple(CriterionToday(str(item["text"]), _value_words(item["value"])) for item in found["today"]),
        tuple(
            CriteriaChange(
                str(item["at"]), str(item["text"]), _optional_value(item["old"]), _optional_value(item["new"])
            )
            for item in found["changes"]
        ),
    )


def _read(status_code: int, answer: Mapping[str, Any]) -> PathAnswer:
    """The answer of ``research.py path``, or of ``short_research`` when the command gave none."""
    try:
        if status_code != 200 or not answer["ok"]:  # noqa: PLR2004
            problem = " ".join(str(item["text"]) for item in answer["problems"])
            return _failed(problem or _UNREADABLE)
        strategies = [_strategy(item) for item in answer["strategies"]]
        return PathAnswer(None, {item.name: item for item in strategies}, _criteria(answer["criteria"]))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        logger.warning("The answer of research.py path cannot be read: %r", exc, extra=_DOMAIN)
        return _failed(_UNREADABLE)


# ── Running the command and keeping its answer ───────────────────────────


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return found.st_mtime_ns, found.st_size


def state_of_files(database: Path, *configs: Path) -> tuple[object, ...]:
    """What the answer depends on. Equal as long as none of these files changed."""
    sources = sorted((str(path.relative_to(_SOURCES)), _stamp(path)) for path in _SOURCES.rglob("*.py"))
    of_database = _stamp(database), _stamp(database.with_name(f"{database.name}-wal"))
    return of_database, tuple(_stamp(config) for config in configs), tuple(sources)


class PathCache:
    """Runs ``research.py path``, one call at a time, and remembers its good answers."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._kept: dict[tuple[str, ...], tuple[tuple[object, ...], PathAnswer]] = {}

    async def get(self, dashboard: Dashboard, *names: str) -> PathAnswer:
        """Where the strategies *names* stand, or all of them without a name."""
        database = database_of(dashboard)
        config = dashboard.settings.research_config_path
        portfolio = dashboard.settings.research.storage.portfolio_file
        configs = [config, *([Path(portfolio).resolve()] if portfolio else [])]
        async with self._lock:
            try:
                # Taken before the command runs: what changes meanwhile is worked out again next time.
                files = await run_in_threadpool(state_of_files, database, *configs)
            except OSError as exc:
                logger.warning("Cannot look at the files of the overview: %s", exc, extra=_DOMAIN)
                return _failed("The research database or the config cannot be read.")
            kept = self._kept.get(names)
            if kept is not None and kept[0] == files:
                return kept[1]
            answer = _read(*await _run(config, names))
            if answer.problem is None:
                self._kept[names] = (files, answer)
            return answer


async def _run(config: Path, names: Sequence[str]) -> tuple[int, dict[str, Any]]:
    """The command. While that of a page that was closed still runs, it waits for its turn."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        status_code, answer = await short_research(config, ["path", *names], _WHAT, own_turn=True)
        if status_code != 429 or loop.time() >= deadline:  # noqa: PLR2004 - another one runs
            return status_code, answer
        await asyncio.sleep(_RETRY_SECONDS)
