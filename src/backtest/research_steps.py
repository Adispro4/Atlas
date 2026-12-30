"""Search, walk-forward and the check on unseen data of a version of a built strategy.

Each is saved as a step in the research database. What they decide comes from
``research_rules.py``, and every run is the strategy backtest. The design is in
section 11 of ``docs/specs/dashboard/spec.md``.
"""

from __future__ import annotations

import itertools
import logging
import math
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.backtest.metrics import sharpe_ratio
from src.backtest.research_rules import (
    Outcome,
    choose,
    confidence,
    judge,
    walk_forward_windows,
)
from src.backtest.strategy_runs import (
    RunEvent,
    StrategyBacktestRequest,
    StrategyRun,
    code_version_of_atlas,
    first_unseen_of,
    load_symbols,
    plan_run,
    run_backtest,
    run_settings,
    source_reader,
    stored_rates,
    tested_form,
)
from src.backtest.tries import Setup, Tries, Try, process_count, run_try
from src.core.currency import MissingRateError
from src.core.definitions import DefinitionStore, StoredDefinition
from src.core.errors import StrategyBacktestError
from src.core.releases import open_read_only
from src.core.research_store import (
    NewStep,
    ResearchDay,
    ResearchPeriods,
    ResearchStore,
    ResearchTry,
    first_unseen_day,
)
from src.data.historical.providers import IBKR, check_provider, provider_root
from src.strategy.building import check_draft
from src.strategy.ranges import Range, check_ranges, numbers_of, template, value_at, with_numbers


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from src.backtest.research_rules import Choice, Setting
    from src.backtest.strategy_runs import RunPlan, StoredSymbol
    from src.backtest.tries import Tried
    from src.core.config import SystemConfig
    from src.core.currency import ExchangeRates
    from src.core.research_store import ResearchStep
    from src.strategy.definition import StrategyDraft


__all__: list[str] = [
    "StepRequest",
    "check",
    "covering_search",
    "estimate",
    "needs_search",
    "same_costs",
    "search",
    "walk_forward",
]

_COSTS = ("transaction_costs", "default_slippage_bps", "rebalance_fixed_cost_usd")

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_PROGRESS_SECONDS = 1.0


class StepRequest(BaseModel):
    """What a step is asked to do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: str
    version: int | None = Field(default=None, ge=1)
    """``None``: the newest."""
    start: date | None = None
    """First day to develop. A search needs it."""
    ranges: tuple[Range, ...] = ()
    """What a search tries."""
    provider: str = IBKR
    created_by: str = Field(default="operator", min_length=1, max_length=100)
    batch: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, value: str) -> str:
        return check_provider(value)


@dataclass(frozen=True)
class _Candidate:
    """The saved version that a step is about."""

    stored: StoredDefinition
    draft: StrategyDraft
    source: str
    fingerprint: str
    code_hash: str

    @property
    def name(self) -> str:
        return self.stored.name

    @property
    def symbols(self) -> list[str]:
        """What it trades or reads."""
        definition = self.draft.definition
        if definition.kind == "ranked":
            return list(definition.symbols)
        return [self.draft.symbol, *definition.other_symbols]

    def run(self, parameters: Mapping[str, Any], **values: Any) -> StrategyRun:
        """The entry of a backtest of these *parameters*."""
        return StrategyRun(
            name=self.name,
            file=self.stored.file,
            symbol=self.draft.symbol,
            schedule=self.draft.schedule,
            parameters=dict(parameters),
            **values,
        )


@dataclass(frozen=True)
class _Combination:
    """One set of numbers from the ranges."""

    setting: Setting
    parameters: dict[str, Any]
    bars_needed: int
    numbers: dict[str, float]

    @property
    def label(self) -> str:
        if not self.numbers:
            return "the numbers of the version"
        return ", ".join(f"{path} = {value:g}" for path, value in self.numbers.items())


# ── What a search covers (R71) ───────────────────────────────────────────


def needs_search(store: ResearchStore, strategy: str) -> bool:
    """Whether numbers of the strategy, of its origin or of a copy were ever searched over ranges."""
    return any(step.step == "search" and step.status == "finished" for step in store.steps(*store.family(strategy)))


def same_costs(step: ResearchStep, config: SystemConfig) -> bool:
    """Whether the step ran with the commissions and the slippage of today."""
    then, today = step.settings["backtest"], run_settings(config)["backtest"]
    return all(then.get(name) == today[name] for name in _COSTS)


def covering_search(store: ResearchStore, version: StoredDefinition) -> ResearchStep | None:
    """The newest finished search that tried exactly these rules with these numbers.

    It may be of the strategy, of its origin or of a copy. The rules are those of
    the version apart from the name and the ranged numbers.
    """
    for step in store.steps(*store.family(version.name)):
        if step.step != "search" or step.status != "finished" or step.result is None:
            continue
        if (step.symbol, step.schedule) != (version.symbol, version.schedule):
            continue
        ranges = [Range.model_validate(item) for item in step.result["ranges"]]
        paths = [path for wanted in ranges for path in wanted.paths]
        try:
            mine, theirs = template(dict(version.definition), paths), template(dict(step.parameters), paths)
        except ValueError:  # one of them has no such places, or can no longer be read
            continue
        if mine | {"name": None} != theirs | {"name": None}:
            continue
        setting = _setting_of(dict(version.definition), ranges)
        if setting is not None and any(one.setting == setting for one in store.tries(step.step_id)):
            return step
    return None


def _setting_of(definition: dict[str, Any], ranges: Sequence[Range]) -> Setting | None:
    """Which values of the ranges the definition has, or ``None`` if it has others."""
    setting = []
    for wanted in ranges:
        values = {value_at(definition, path) for path in wanted.paths}
        if len(values) != 1 or (value := values.pop()) not in wanted.values:
            return None
        setting.append(wanted.values.index(value))
    return tuple(setting)


# ── Search ───────────────────────────────────────────────────────────────


def search(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Try every combination of the ranges on the days to develop, and return the ID of the step.

    The last event says how it ended. Raises ``ValueError`` without saving a
    step if it cannot begin, and ``sqlite3.Error`` or ``OSError`` if it cannot
    be saved.
    """
    name, ranges, provider, start = request.strategy, request.ranges, request.provider, _start_of(request)
    candidate = _candidate(config, name, request.version, implementations)
    combinations, left_out = _combinations(candidate, ranges)
    store = _store(config)
    step_id = _begin(store, config, candidate, "search", request, start)

    def work() -> bool:
        on_event(
            RunEvent(
                "notice",
                step_id,
                f"{len(combinations)} combinations to try, {left_out} left out because the strategy refuses them",
            )
        )
        rates = stored_rates(config)
        symbols = _bars(config, candidate, provider)
        plan = _develop_plan(
            config, candidate, _longest(combinations), start, provider, rates, symbols,
            first_unseen_of(config, [name]),
        )  # fmt: skip
        for notice in plan.notices:
            on_event(RunEvent("notice", step_id, notice))
        first, last = plan.first_day, plan.sessions[-1]
        progress = _Progress(store, step_id, len(combinations), on_event)
        setup = _setup(config, candidate, provider, rates, symbols)
        with Tries(setup, _processes(config, len(combinations))) as tries:
            done = tries.run(
                [Try(one.label, one.parameters, first, last) for one in combinations], stop_requested, progress
            )
        if done is None:
            return False

        sizes = [len(wanted.values) for wanted in ranges]
        results = {one.setting: (one, tried) for one, tried in zip(combinations, done, strict=True)}
        outcomes = {setting: _outcome(tried) for setting, (_, tried) in results.items()}
        share = config.backtest.least_neighbour_share
        choice = choose(sizes, outcomes, share)
        best = max(outcomes, key=lambda setting: (outcomes[setting].sharpe, tuple(-place for place in setting)))
        neighbourhoods = {setting: judge(sizes, outcomes, setting, share).neighbourhood for setting in outcomes}

        def described(setting: Setting) -> dict[str, Any]:
            one, tried = results[setting]
            values = {key: value for key, value in asdict(tried).items() if key != "days"}
            return {"numbers": one.numbers, "neighbourhood": neighbourhoods[setting], **values}

        proposed = results[choice.setting][0]
        saved = None
        if not choice.flags and proposed.parameters != dict(candidate.stored.definition):
            saved = _version_with(config, candidate, proposed.parameters, step_id, request)
            on_event(RunEvent("notice", step_id, f"the proposed numbers are version {saved} of {name}"))
        store.finish(
            step_id,
            result={
                "ranges": [wanted.model_dump(mode="json") for wanted in ranges],
                "combinations": len(combinations),
                "left_out": left_out,
                "proposed": described(choice.setting),
                "best": described(best),
                "neighbours": choice.neighbours,
                "flags": list(choice.flags),
                "at_edge": _at_edge(proposed, ranges, choice),
                "version": saved,
            },
            first_day=first,
            last_day=last,
            tries=[
                ResearchTry(
                    number=number,
                    setting=one.setting,
                    numbers=one.numbers,
                    total_return=tried.total_return,
                    sharpe=tried.sharpe,
                    max_drawdown=tried.max_drawdown,
                    trades=tried.trades,
                    neighbourhood=neighbourhoods[one.setting],
                )
                for number, (one, tried) in enumerate(results.values(), start=1)
            ],
        )
        return True

    return _carry_out(store, step_id, start, on_event, stop_requested, work)


def estimate(request: StepRequest, config: SystemConfig, *, implementations: Path) -> dict[str, Any]:
    """How many combinations a search would try and how long it would take, from one run. Saves nothing.

    Raises ``ValueError``, ``StrategyBacktestError``, ``MissingRateError``,
    ``sqlite3.Error`` or ``OSError``.
    """
    name, provider, start = request.strategy, request.provider, _start_of(request)
    candidate = _candidate(config, name, request.version, implementations)
    combinations, left_out = _combinations(candidate, request.ranges)
    periods = ResearchPeriods(Path(config.storage.strategy_registry_db))
    rates = stored_rates(config)
    symbols = _bars(config, candidate, provider)
    longest = _longest(combinations)
    plan = _develop_plan(
        config, candidate, longest, start, provider, rates, symbols,
        lambda sessions: periods.unseen_from(name) or first_unseen_day(sessions, config.backtest.oos_split_ratio),
    )  # fmt: skip
    setup = _setup(config, candidate, provider, rates, symbols)
    began = time.monotonic()
    run_try(setup, Try(longest.label, longest.parameters, plan.first_day, plan.sessions[-1]), lambda: False)
    one_run = time.monotonic() - began
    processes = _processes(config, len(combinations))
    return {
        "combinations": len(combinations),
        "left_out": left_out,
        "processes": processes,
        "seconds": round(one_run * math.ceil(len(combinations) / processes), 1),
    }


def _at_edge(proposed: _Combination, ranges: Sequence[Range], choice: Choice) -> list[str]:
    """In words, the ranges at whose end the proposed value lies."""
    numbers = {number.path: number for number in numbers_of(proposed.parameters)}
    texts = []
    for place in choice.at_edge:
        wanted = ranges[place]
        number = numbers[wanted.paths[0]]
        name = f"{number.where}, {number.title}" if number.where else number.title
        if len(wanted.paths) > 1:
            name += f" (and {len(wanted.paths) - 1} more that move with it)"
        end = "lowest" if choice.setting[place] == 0 else "highest"
        texts.append(
            f"{name}: {number.value:g} is the {end} value of the range from {wanted.values[0]:g} to "
            f"{wanted.values[-1]:g}, so a wider range could be better"
        )
    return texts


def _version_with(
    config: SystemConfig,
    candidate: _Candidate,
    parameters: dict[str, Any],
    step_id: str,
    request: StepRequest,
) -> int:
    """The version that holds these numbers. It is saved if there is none yet."""
    definitions = DefinitionStore(Path(config.storage.strategy_registry_db))
    stored = candidate.stored
    versions = definitions.versions(candidate.name)
    for item in versions:
        if (
            item.deleted_at is None
            and dict(item.definition) == parameters
            and (item.symbol, item.schedule) == (stored.symbol, stored.schedule)
        ):
            return item.version
    saved = definitions.save(
        StoredDefinition(
            name=stored.name,
            version=0,
            kind=stored.kind,
            symbol=stored.symbol,
            schedule=stored.schedule,
            definition=parameters,
            idea=stored.idea,
            note=f"Numbers from search {step_id}",
            created_by=request.created_by,
            batch=request.batch,
            copied_from=versions[0].copied_from,
        )
    )
    if dict(saved.definition) != parameters:
        msg = f"the numbers of the search were not saved: version {saved.version} holds others"
        raise StrategyBacktestError(msg)
    return saved.version


# ── Walk-forward ─────────────────────────────────────────────────────────


def walk_forward(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Choose numbers on one window after the other and run them on the next. Returns the ID of the step.

    Without a search the version itself runs. Without a start in the request it
    is that of the search, or of the last test to develop the version. Raises as
    ``search()``.
    """
    name, provider, start = request.strategy, request.provider, request.start
    candidate = _candidate(config, name, request.version, implementations)
    store = _store(config)
    covering = covering_search(store, candidate.stored)
    ranges: list[Range] = []
    if covering is not None:
        assert covering.result is not None
        ranges = [Range.model_validate(item) for item in covering.result["ranges"]]
        combinations, _ = _combinations(candidate, ranges)
        start = start or covering.start
    elif needs_search(store, name):
        msg = (
            f"numbers of {name} were searched over ranges, and no search covers version {candidate.stored.version}: "
            "its other rules differ, or its numbers were not among those that were tried. Search this version first"
        )
        raise ValueError(msg)
    else:
        combinations = [_Combination((), dict(candidate.stored.definition), candidate.draft.definition.bars_needed, {})]
    start = start or _developed_from(store, candidate.stored)
    if start is None:
        msg = f"say from which day: {name} version {candidate.stored.version} has not been tested to develop it yet"
        raise ValueError(msg)
    step_id = _begin(
        store, config, candidate, "walk_forward", request, start,
        source_step=None if covering is None else covering.step_id,
    )  # fmt: skip

    def work() -> bool:
        settings = config.backtest
        rates = stored_rates(config)
        symbols = _bars(config, candidate, provider)
        plan = _develop_plan(
            config, candidate, _longest(combinations), start, provider, rates, symbols,
            first_unseen_of(config, [name]),
        )  # fmt: skip
        for notice in plan.notices:
            on_event(RunEvent("notice", step_id, notice))
        sessions = [day for day in plan.sessions if day >= plan.first_day]
        windows = walk_forward_windows(
            sessions,
            settings.walk_forward_windows,
            settings.walk_forward_tuning_ratio,
            fixed_start=settings.walk_forward_fixed_start,
        )
        progress = _Progress(store, step_id, len(windows) * (len(combinations) + 1), on_event)
        setup = _setup(config, candidate, provider, rates, symbols)
        rows: list[dict[str, Any]] = []
        days: list[ResearchDay] = []
        with Tries(setup, _processes(config, len(combinations))) as tries:
            for number, window in enumerate(windows, start=1):
                tuned = tries.run(
                    [Try(one.label, one.parameters, window.tune_from, window.tune_to) for one in combinations],
                    stop_requested,
                    progress,
                )
                if tuned is None:
                    return False
                results = {one.setting: (one, tried) for one, tried in zip(combinations, tuned, strict=True)}
                setting: Setting = ()
                flags: tuple[str, ...] = ()
                if ranges:
                    choice = choose(
                        [len(wanted.values) for wanted in ranges],
                        {key: _outcome(tried) for key, (_, tried) in results.items()},
                        settings.least_neighbour_share,
                    )
                    setting, flags = choice.setting, choice.flags
                chosen, in_tuning = results[setting]
                tested = tries.run(
                    [Try(chosen.label, chosen.parameters, window.test_from, window.test_to, with_days=True)],
                    stop_requested,
                    progress,
                )
                if tested is None:
                    return False
                [test] = tested
                days += [ResearchDay(number, day, value) for day, value in test.days]
                rows.append(
                    {
                        **{key: value.isoformat() for key, value in asdict(window).items()},
                        "numbers": chosen.numbers,
                        "flags": list(flags),
                        "tuning_sharpe": in_tuning.sharpe,
                        "sharpe": test.sharpe,
                        "total_return": test.total_return,
                        "max_drawdown": test.max_drawdown,
                        "trades": test.trades,
                    }
                )
        store.finish(
            step_id,
            result={"windows": rows, "overall": _overall(rows, [day.daily_return for day in days])},
            first_day=sessions[0],
            last_day=sessions[-1],
            days=days,
        )
        return True

    return _carry_out(store, step_id, start, on_event, stop_requested, work)


def _overall(windows: Sequence[Mapping[str, Any]], returns: Sequence[float]) -> dict[str, Any]:
    """All test windows together."""
    curve = np.cumprod(np.concatenate(([1.0], 1.0 + np.asarray(returns, dtype=np.float64))))
    sharpe = sharpe_ratio(curve, None)
    sharpe = sharpe if math.isfinite(sharpe) else 0.0
    tuning = sum(window["tuning_sharpe"] for window in windows) / len(windows)
    return {
        "total_return": float(curve[-1] - 1),
        "sharpe": sharpe,
        "trades": sum(window["trades"] for window in windows),
        # Tuning windows overlap, so their days cannot be put together. Their Sharpe ratios are averaged.
        "efficiency": sharpe / tuning if tuning > 0 else None,
    }


def _developed_from(store: ResearchStore, version: StoredDefinition) -> date | None:
    """The start of the newest test to develop this version, or search that tried or saved it."""
    found = store.develop_starts(version.name, version.version)
    found += [
        (step.created_at, step.start)
        for step in store.steps(version.name)
        if step.step == "search"
        and step.status == "finished"
        and step.result is not None
        and version.version in {step.version, step.result["version"]}
    ]
    return max(found)[1] if found else None


# ── The check on unseen data ─────────────────────────────────────────────


def check(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Run the version over its whole period, score what was unseen, and return the ID of the step (R77).

    It needs a finished walk-forward of exactly this candidate. Raises as ``search()``.
    """
    name = request.strategy
    if request.provider != IBKR:
        msg = f"the check on unseen data uses IBKR's prices only, not those of {request.provider}"
        raise ValueError(msg)
    candidate = _candidate(config, name, request.version, implementations)
    store = _store(config)
    searched = needs_search(store, name)
    walk = next(
        (
            step
            for step in store.steps(name)
            if step.step == "walk_forward"
            and step.status == "finished"
            and step.fingerprint == candidate.fingerprint
            and step.provider == IBKR
            and same_costs(step, config)
            # One from before the first search only ran the version, and says nothing about how its numbers were chosen.
            and (step.source_step is not None or not searched)
        ),
        None,
    )
    if walk is None:
        msg = (
            f"there is no finished walk-forward on IBKR's prices of {name} version {candidate.stored.version} as it "
            f"and Atlas are now{', with the ranges of its search' if searched else ''}. Run walk-forward first"
        )
        raise ValueError(msg)
    unseen = ResearchPeriods(Path(config.storage.strategy_registry_db)).unseen_from(name)
    if unseen is None:
        msg = f"no days of {name} are kept aside"
        raise ValueError(msg)
    start = _developed_from(store, candidate.stored) or walk.start
    covering = covering_search(store, candidate.stored)
    tried = 1 if covering is None or covering.result is None else covering.result["combinations"]
    whole_period = StrategyBacktestRequest(
        strategies=[
            candidate.run(candidate.stored.definition, version=candidate.stored.version, combinations_tried=tried)
        ],
        start=start,
        label=f"check of {name} {candidate.stored.version}",
        unseen_from=unseen,
        created_by=request.created_by,
        batch=request.batch,
    )
    step_id = _begin(store, config, candidate, "check", request, start, source_step=walk.step_id)

    def work() -> bool:
        ended = RunEvent("failed", "", "the backtest did not say how it ended")

        def forward(event: RunEvent) -> None:
            nonlocal ended
            if event.kind == "started":
                store.progress(step_id, 0.0, run_id=event.run_id)
                on_event(RunEvent("notice", step_id, event.text))
            elif event.kind in {"notice", "progress"}:
                if event.share is not None:
                    store.progress(step_id, event.share)
                on_event(RunEvent(event.kind, step_id, event.text, event.day, event.share))
            else:
                ended = event

        run_id = run_backtest(
            whole_period, config, implementations=implementations, on_event=forward, stop_requested=stop_requested
        )
        if ended.kind == "stopped":
            return False
        if ended.kind != "finished":
            raise StrategyBacktestError(ended.text)
        run = _read_run(Path(config.storage.strategy_registry_db), run_id, name)
        if run.fingerprint != candidate.fingerprint:
            msg = "the code or the settings changed while the check ran. Run walk-forward and the check again"
            raise StrategyBacktestError(msg)
        result = _scored(config, store, name, walk, run, unseen)
        store.finish(step_id, result=result, first_day=run.first_day, last_day=run.last_day)
        return True

    return _carry_out(store, step_id, start, on_event, stop_requested, work)


def _scored(
    config: SystemConfig,
    store: ResearchStore,
    name: str,
    walk: ResearchStep,
    run: _SavedRun,
    unseen: date,
) -> dict[str, Any]:
    """The result of a check: the score over all unseen days, and whether it passes."""
    before = run.initial_equity
    unseen_start: float | None = None
    returns: list[float] = []
    for day, equity in run.equity:
        if day >= unseen:
            if before <= 0:
                msg = f"its capital was lost before {day}, so that day has no return"
                raise StrategyBacktestError(msg)
            unseen_start = before if unseen_start is None else unseen_start
            returns.append(equity / before - 1)
        before = equity
    if unseen_start is None:
        msg = f"there are no daily bars from {unseen} on. Download the newest prices"
        raise StrategyBacktestError(msg)

    tested = store.days(walk.step_id)
    if any(day.day >= unseen for day in tested):
        msg = f"the walk-forward has days from {unseen} on. Run it again"
        raise StrategyBacktestError(msg)
    assert walk.result is not None
    trades = walk.result["overall"]["trades"] + sum(day >= unseen for day in run.exit_days)
    versions = store.versions_tested(name)
    judged = confidence(
        [day.daily_return for day in tested] + returns,
        trades,
        versions,
        least_score=config.backtest.least_confidence,
        least_trades=config.backtest.least_unseen_trades,
    )
    unseen_return = before / unseen_start - 1
    reasons = _reasons(judged.score, judged.mark, judged.enough_trades, trades, versions, config)
    if unseen_return <= 0:
        reasons.append(f"The unseen days from {unseen} did not make money after costs: {unseen_return:.2%}.")
    return {
        "score": judged.score,
        "mark": judged.mark,
        "trades": trades,
        "versions": versions,
        "unseen_from": unseen.isoformat(),
        "unseen_return": unseen_return,
        "passed": judged.passed and unseen_return > 0,
        "reasons": reasons,
    }


def _reasons(
    score: float | None, mark: float, enough: bool, trades: int, versions: int, config: SystemConfig
) -> list[str]:
    reasons = []
    if not enough:
        reasons.append(
            f"There is not enough evidence: {trades} trades were closed on unseen days, and at least "
            f"{config.backtest.least_unseen_trades} are needed. Use a longer period or more symbols."
        )
    if score is None:
        reasons.append("The daily returns do not say how sure the result is: there are too few, or they do not vary.")
    elif score < mark:
        tested = "1 version was" if versions == 1 else f"{versions} versions were"
        reasons.append(f"The score is {score:.2%} and must be at least {mark:.2%}, as {tested} tested.")
    return reasons


@dataclass(frozen=True)
class _SavedRun:
    """What the check needs of the backtest that it made."""

    fingerprint: str
    initial_equity: float
    """In GBP."""
    first_day: date
    last_day: date
    equity: list[tuple[date, float]]
    exit_days: list[date]


def _read_run(database: Path, run_id: str, strategy: str) -> _SavedRun:
    with closing(open_read_only(database)) as connection:
        [(initial, first, last)] = connection.execute(
            "SELECT initial_equity, first_day, last_day FROM backtest_runs WHERE run_id = ?", (run_id,)
        )
        [(fingerprint,)] = connection.execute(
            "SELECT fingerprint FROM backtest_strategies WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        )
        equity = connection.execute(
            "SELECT day, equity FROM backtest_equity WHERE run_id = ? AND strategy = ? AND currency = 'GBP' "
            "ORDER BY day",
            (run_id, strategy),
        ).fetchall()
        exits = connection.execute(
            "SELECT exit_day FROM backtest_trades WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        ).fetchall()
    return _SavedRun(
        fingerprint=fingerprint,
        initial_equity=initial,
        first_day=date.fromisoformat(first),
        last_day=date.fromisoformat(last),
        equity=[(date.fromisoformat(day), value) for day, value in equity],
        exit_days=[date.fromisoformat(day) for (day,) in exits],
    )


# ── What the steps share ─────────────────────────────────────────────────


def _store(config: SystemConfig) -> ResearchStore:
    return ResearchStore(Path(config.storage.strategy_registry_db))


def _candidate(config: SystemConfig, name: str, version: int | None, implementations: Path) -> _Candidate:
    """The saved version. Raises ``ValueError`` if there is none that can be used."""
    stored = DefinitionStore(Path(config.storage.strategy_registry_db)).get(name, version)
    if stored is None:
        if (implementations / f"{name}.py").exists():
            msg = f"{name} is written as code. Only a strategy built from components can be searched and checked"
        elif version is None:
            msg = f"there is no strategy {name}"
        else:
            msg = f"there is no version {version} of {name}"
        raise ValueError(msg)
    values = {"definition": dict(stored.definition), "symbol": stored.symbol, "schedule": stored.schedule}
    draft, problems = check_draft(values)
    if draft is None:
        text = "; ".join(f"{item['field']}: {item['text']}" for item in problems)
        msg = f"version {stored.version} of {name} can no longer be read: {text}"
        raise ValueError(msg)
    run = StrategyRun(
        name=name,
        file=stored.file,
        symbol=stored.symbol,
        schedule=draft.schedule,
        parameters=dict(stored.definition),
    )
    try:
        source = source_reader(implementations)(run)
        form = tested_form(run, source, config)
    except StrategyBacktestError as exc:
        raise ValueError(str(exc)) from exc
    return _Candidate(stored, draft, source, form.fingerprint, form.code_hash)


def _combinations(candidate: _Candidate, ranges: Sequence[Range]) -> tuple[list[_Combination], int]:
    """Every combination that the strategy accepts, and how many it refuses. Raises ``ValueError``."""
    definition = dict(candidate.stored.definition)
    if problems := check_ranges(definition, ranges):
        msg = "; ".join(f"{item['field']}: {item['text']}" for item in problems)
        raise ValueError(msg)
    accepted = []
    left_out = 0
    for setting in itertools.product(*(range(len(wanted.values)) for wanted in ranges)):
        draft, _ = check_draft(
            {
                "definition": with_numbers(definition, ranges, setting),
                "symbol": candidate.draft.symbol,
                "schedule": candidate.draft.schedule,
            }
        )
        if draft is None:
            left_out += 1
            continue
        numbers = {
            path: wanted.values[place] for wanted, place in zip(ranges, setting, strict=True) for path in wanted.paths
        }
        parameters = draft.definition.model_dump(mode="json")
        accepted.append(_Combination(setting, parameters, draft.definition.bars_needed, numbers))
    if not accepted:
        msg = f"the strategy refuses all {left_out} combinations of the ranges"
        raise ValueError(msg)
    return accepted, left_out


def _longest(combinations: Sequence[_Combination]) -> _Combination:
    """The one with the longest warm-up. Its first day is where all of them begin."""
    return max(combinations, key=lambda one: one.bars_needed)


def _start_of(request: StepRequest) -> date:
    if request.start is None:
        msg = "say from which day"
        raise ValueError(msg)
    return request.start


def _bars(config: SystemConfig, candidate: _Candidate, provider: str) -> dict[str, StoredSymbol]:
    root = provider_root(Path(config.storage.historical_data_path).resolve(), provider)
    return load_symbols(sorted(set(candidate.symbols)), root)


def _develop_plan(
    config: SystemConfig,
    candidate: _Candidate,
    combination: _Combination,
    start: date,
    provider: str,
    rates: ExchangeRates,
    symbols: Mapping[str, StoredSymbol],
    first_unseen: Callable[[Sequence[date]], date],
) -> RunPlan:
    """The run over all days to develop from *start*, which says on which days the tries can trade."""
    request = StrategyBacktestRequest(
        strategies=[candidate.run(combination.parameters)], start=start, provider=provider, develop=True
    )
    return plan_run(
        request,
        config,
        lambda _run: candidate.source,
        rates,
        load=lambda names, _root: {name: symbols[name] for name in names},
        first_unseen=first_unseen,
    )


def _setup(
    config: SystemConfig,
    candidate: _Candidate,
    provider: str,
    rates: ExchangeRates,
    symbols: Mapping[str, StoredSymbol],
) -> Setup:
    return Setup(
        config=config,
        strategy=candidate.name,
        file=candidate.stored.file,
        symbol=candidate.draft.symbol,
        schedule=candidate.draft.schedule,
        source=candidate.source,
        code_hash=candidate.code_hash,
        provider=provider,
        symbols=symbols,
        rates=rates,
    )


def _processes(config: SystemConfig, runs: int) -> int:
    return min(process_count(config.backtest.search_processes), runs)


def _outcome(tried: Tried) -> Outcome:
    return Outcome(sharpe=tried.sharpe, total_return=tried.total_return)


class _Progress:
    """Counts the runs that are done, and tells and saves it now and then."""

    def __init__(self, store: ResearchStore, step_id: str, total: int, on_event: Callable[[RunEvent], None]) -> None:
        self._store = store
        self._step_id = step_id
        self._total = total
        self._on_event = on_event
        self._done = 0
        self._told = -math.inf

    def __call__(self) -> None:
        self._done += 1
        if self._done < self._total and time.monotonic() - self._told < _PROGRESS_SECONDS:
            return
        self._told = time.monotonic()
        share = self._done / self._total
        self._store.progress(self._step_id, share)
        self._on_event(
            RunEvent("progress", self._step_id, f"{self._done} of {self._total} runs: {share:.0%}", share=share)
        )


def _begin(
    store: ResearchStore,
    config: SystemConfig,
    candidate: _Candidate,
    step: str,
    request: StepRequest,
    start: date,
    *,
    source_step: str | None = None,
) -> str:
    return store.begin(
        NewStep(
            strategy=candidate.name,
            version=candidate.stored.version,
            step=step,
            fingerprint=candidate.fingerprint,
            parameters=candidate.stored.definition,
            symbol=candidate.stored.symbol,
            schedule=candidate.stored.schedule,
            provider=request.provider,
            start=start,
            settings=run_settings(config),
            code_version=code_version_of_atlas(),
            created_by=request.created_by,
            batch=request.batch,
            source_step=source_step,
        )
    )


def _carry_out(
    store: ResearchStore,
    step_id: str,
    start: date,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
    work: Callable[[], bool],
) -> str:
    """Do the *work* of a step, which saves its results and returns ``False`` if it was stopped."""
    try:
        on_event(RunEvent("started", step_id, f"step {step_id} started"))
        finished = not stop_requested() and work()
    except (StrategyBacktestError, MissingRateError, ValueError) as exc:
        text = str(exc)
        if isinstance(exc, MissingRateError):
            text += f". Download them with `research.py rates --start {start - timedelta(days=30):%Y%m%d}`"
        logger.error("Research step %s failed: %s", step_id, text, extra=_DOMAIN)
        store.close(step_id, "failed", text)
        on_event(RunEvent("failed", step_id, text))
    except Exception as exc:
        logger.exception("Research step %s failed", step_id, extra=_DOMAIN)
        text = f"{type(exc).__name__}: {exc}"
        store.close(step_id, "failed", text)
        on_event(RunEvent("failed", step_id, text))
    except BaseException as exc:
        store.close(step_id, "failed", type(exc).__name__)
        raise
    else:
        if finished:
            on_event(RunEvent("finished", step_id, f"step {step_id} finished"))
        else:
            store.close(step_id, "stopped")
            on_event(RunEvent("stopped", step_id, f"step {step_id} stopped"))
    return step_id
