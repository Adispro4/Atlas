"""Doubled costs, stress periods, Monte Carlo and correlation of one exact form of a strategy.

Each begins at a saved run of that form and is saved as a step in the research
database. None of them saves a run, so none can be promoted. The design is in
section 11 of ``docs/specs/dashboard/spec.md``.
"""

from __future__ import annotations

import json
import math
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from src.backtest.research_steps import evidence, stress_shortcomings
from src.backtest.sessions import sessions_of
from src.backtest.step_base import (
    Progress,
    StepRequest,
    begin,
    candidate_of,
    carry_out,
    open_store,
    plan_over,
    processes_for,
    read_run,
    setup_of,
    stored_bars,
    tested_runs,
    unseen_days,
)
from src.backtest.strategy_runs import RunEvent, holding_curve, stored_rates
from src.backtest.tries import Tries, Try, run_try
from src.core.bar_checks import usable_bars
from src.core.config import TransactionCostConfig
from src.core.currency import VIEW_CURRENCIES, MissingRateError
from src.core.errors import StrategyBacktestError
from src.core.releases import ReleaseError, ReleaseStore, open_read_only
from src.core.resampling import LEAST_DAYS, likely_year
from src.core.research_store import ResearchPeriods
from src.data.historical.providers import IBKR


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from src.backtest.step_base import Candidate
    from src.backtest.strategy_runs import RunPlan, StoredSymbol
    from src.backtest.tries import Tried
    from src.core.config import StressTestScenarioConfig, SystemConfig
    from src.core.currency import ExchangeRates
    from src.core.research_store import ResearchStep, ResearchStore


__all__: list[str] = [
    "LEAST_SHARED",
    "Comparison",
    "compare_returns",
    "correlation",
    "costs",
    "doubled_costs",
    "monte_carlo",
    "stress",
]

LEAST_SHARED = 20
"""Days or weeks that two strategies must share to be compared (R96)."""
_FALLS = (0.1, 0.2, 0.3)


# ── The run that a step begins at ────────────────────────────────────────


@dataclass(frozen=True)
class _Source:
    """The saved run that a step begins at."""

    run_id: str
    provider: str
    first_day: date
    last_day: date
    start_equity: float
    """Of the strategy, in the base currency."""
    symbols: list[str]
    check: ResearchStep | None
    """The finished check that made it, if one did."""

    @property
    def words(self) -> str:
        what = "the check on unseen data" if self.check is not None else "a backtest"
        return f"run {self.run_id} of {what}, from {self.first_day} to {self.last_day}"


def _source_of(config: SystemConfig, store: ResearchStore, candidate: Candidate, request: StepRequest) -> _Source:
    """The run of exactly this form: the one asked for, else that of the newest check, else the newest to develop.

    Raises ``ValueError``.
    """
    runs = tested_runs(config, candidate.form)
    found = {run.run_id: run for run in runs}
    checks = {
        step.run_id: step
        for step in reversed(store.steps(candidate.name))
        if step.step == "check" and step.status == "finished" and step.fingerprint == candidate.form.fingerprint
    }
    if request.run is not None:
        chosen = found.get(request.run)
        if chosen is None:
            msg = (
                f"run {request.run} did not test {candidate.words} as it and Atlas are now. "
                "Test it again with `research.py strategy-backtest`"
            )
            raise ValueError(msg)
    else:
        newest = evidence(store, candidate.form).check
        chosen = found.get(newest.run_id) if newest is not None and newest.run_id is not None else None
        chosen = chosen or next((run for run in runs if run.request.develop), None)
    if chosen is None:
        msg = (
            f"there is no finished backtest of {candidate.words} as it and Atlas are now. Run "
            f"`research.py cycle {candidate.name} --start YYYYMMDD --until backtest` or test it in the dashboard first"
        )
        raise ValueError(msg)
    return _Source(
        run_id=chosen.run_id,
        provider=chosen.request.provider,
        first_day=chosen.first_day,
        last_day=chosen.last_day,
        start_equity=chosen.start_equity,
        symbols=chosen.symbols,
        check=checks.get(chosen.run_id),
    )


def _step(
    name: str,
    request: StepRequest,
    config: SystemConfig,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
    work: Callable[[ResearchStore, str, Candidate, _Source], dict[str, Any] | None],
    *,
    refuse: Callable[[Candidate, _Source], None] = lambda _candidate, _source: None,
) -> str:
    """Save a step *name* that does *work* from its source run. *work* returns ``None`` if it was stopped."""
    candidate = candidate_of(config, request, implementations)
    store = open_store(config)
    source = _source_of(config, store, candidate, request)
    refuse(candidate, source)
    step_id = begin(
        store, config, candidate, name, request.model_copy(update={"provider": source.provider}), source.first_day,
        source_step=None if source.check is None else source.check.step_id,
    )  # fmt: skip

    def run() -> bool:
        on_event(RunEvent("notice", step_id, f"begins at {source.words}"))
        result = work(store, step_id, candidate, source)
        if result is None:
            return False
        store.finish(
            step_id,
            result=result | {"source_run": source.run_id},
            first_day=source.first_day,
            last_day=source.last_day,
        )
        return True

    return carry_out(store, step_id, source.first_day, on_event, stop_requested, run)


# ── Days of a period ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Period:
    """A period that can be tested on all its sessions, or why it cannot."""

    plan: RunPlan | None
    text: str
    """Why not. For a period that can be tested, what is missing inside it."""


def _whole_period(
    config: SystemConfig,
    candidate: Candidate,
    provider: str,
    symbols: Mapping[str, StoredSymbol],
    rates: ExchangeRates,
    start: date,
    end: date,
) -> _Period:
    """The run from the first to the last session of the strategy's market from *start* to *end*, never shorter."""
    market = config.execution.market_of(candidate.form.symbols[0])
    sessions = sessions_of(market, start, end)
    if not sessions:
        return _Period(None, f"the market was not open from {start} to {end}")
    first, last = sessions[0], sessions[-1]
    days = {
        symbol: [stamp.date() for stamp in usable_bars(symbols[symbol].bars).index]
        for symbol in sorted(candidate.symbols)
    }
    needed: dict[str, tuple[date, date]] = {}
    for symbol in days:
        needed[symbol] = first, last
        if (other := config.execution.market_of(symbol)) is not market:  # which the strategy only reads
            theirs = [day for day in sessions_of(other, start, end) if day < last]
            needed[symbol] = (theirs[0], theirs[-1]) if theirs else (last, last)
    uncovered = [
        f"{symbol} has {f'daily bars from {own[0]} to {own[-1]} only' if own else 'no daily bars'}"
        for symbol, own in days.items()
        if not own or own[0] > needed[symbol][0] or own[-1] < needed[symbol][1]
    ]
    if uncovered:
        return _Period(None, f"the prices do not cover {first} to {last}: {'; '.join(uncovered)}")
    try:
        for currency in sorted({*VIEW_CURRENCIES, *(symbols[symbol].currency for symbol in days)}):
            rates.rate(currency, config.risk.base_currency, first)
    except MissingRateError as exc:
        return _Period(None, f"{exc}. Download them with `research.py rates --start {first:%Y%m%d}`")
    plan, why = _planned(config, candidate, provider, symbols, days, first, last)
    if plan is None:
        return _Period(None, why)
    gaps = [
        f"{symbol} has no daily bar on {missing} of the {len(sessions)} days"
        for symbol, own in days.items()
        if (missing := len(set(sessions) - set(own)))
    ]
    return _Period(plan, "; ".join(gaps))


def _planned(
    config: SystemConfig,
    candidate: Candidate,
    provider: str,
    symbols: Mapping[str, StoredSymbol],
    days: Mapping[str, list[date]],
    first: date,
    last: date,
) -> tuple[RunPlan | None, str]:
    """The run from *first* to *last*, or why the stored *days* of bars do not allow exactly that."""
    first_bars = "; ".join(f"{symbol} begins on {own[0]}" for symbol, own in days.items())
    too_few = f"there are too few daily bars before {first} for the warm-up: {first_bars}"
    try:
        plan = plan_over(config, candidate, candidate.run.parameters, first, provider, symbols, end=last)
    except StrategyBacktestError as exc:
        return None, f"{too_few} ({exc})"
    if plan.first_day != first:
        return None, too_few
    if plan.days[-1] != last:
        return None, f"the prices allow a run to {plan.days[-1]} only, not to {last}"
    return plan, ""


# ── Doubled costs ────────────────────────────────────────────────────────


def doubled_costs(config: SystemConfig) -> SystemConfig:
    """*config* with every commission, minimum, maximum and the slippage doubled."""

    def double(cost: TransactionCostConfig) -> TransactionCostConfig:
        # A maximum of 0 means none, and stays so.
        return cost.model_copy(
            update={
                "rate": 2 * cost.rate,
                "minimum": 2 * cost.minimum,
                "maximum_pct": min(2 * cost.maximum_pct, 100.0),
            }
        )

    settings = config.backtest
    # US shares without an entry pay the default, which must be doubled too.
    by_class = {"equities": TransactionCostConfig()} | settings.transaction_costs
    backtest = settings.model_copy(
        update={
            "transaction_costs": {name: double(cost) for name, cost in by_class.items()},
            "london_costs": {name: double(cost) for name, cost in settings.london_costs.items()},
            "default_slippage_bps": 2 * settings.default_slippage_bps,
            "rebalance_fixed_cost_usd": 2 * settings.rebalance_fixed_cost_usd,
        }
    )
    return config.model_copy(update={"backtest": backtest})


def _figures(tried: Tried) -> dict[str, Any]:
    return {
        "total_return": tried.total_return,
        "sharpe": tried.sharpe,
        "max_drawdown": tried.max_drawdown,
        "trades": tried.trades,
    }


def costs(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Run the days of the source run with the usual and with doubled costs, and return the ID of the step.

    Raises as ``research_steps.search()``.
    """

    def work(store: ResearchStore, step_id: str, candidate: Candidate, source: _Source) -> dict[str, Any] | None:
        rates = stored_rates(config)
        symbols = stored_bars(config, candidate, source.provider)
        period = _whole_period(config, candidate, source.provider, symbols, rates, source.first_day, source.last_day)
        if period.plan is None:
            raise StrategyBacktestError(period.text)
        usual = setup_of(config, candidate, source.provider, rates, symbols)
        setups = {"usual": usual, "doubled": replace(usual, config=doubled_costs(config))}
        progress = Progress(store, step_id, len(setups), on_event)
        result = {}
        for name, setup in setups.items():
            one = Try(f"{name} costs", candidate.run.parameters, period.plan.first_day, period.plan.days[-1])
            tried = run_try(setup, one, stop_requested)
            if tried is None:
                return None
            result[name] = _figures(tried)
            progress()
        return result

    return _step("costs", request, config, implementations, on_event, stop_requested, work)


# ── Stress periods ───────────────────────────────────────────────────────


def _day(scenario: StressTestScenarioConfig, text: str) -> date:
    try:
        return datetime.strptime(text, "%Y%m%d").date()  # noqa: DTZ007
    except ValueError as exc:
        msg = f"stress_test.scenarios {scenario.name}: {text!r} is not a date as YYYYMMDD"
        raise ValueError(msg) from exc


def stress(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Run the strategy over each period of ``stress_test.scenarios`` and return the ID of the step.

    Raises as ``research_steps.search()``.
    """
    scenarios = [(item, _day(item, item.start), _day(item, item.end)) for item in config.stress_test.scenarios]
    if not scenarios:
        msg = "there are no stress periods. Add them to the config under stress_test.scenarios"
        raise ValueError(msg)

    def work(store: ResearchStore, step_id: str, candidate: Candidate, source: _Source) -> dict[str, Any] | None:
        rates = stored_rates(config)
        symbols = stored_bars(config, candidate, source.provider)
        unseen = ResearchPeriods(Path(config.storage.strategy_registry_db)).unseen_from(candidate.name)
        checked = evidence(store, candidate.form).check is not None
        rows: list[dict[str, Any]] = []
        testable: list[tuple[int, RunPlan]] = []
        for scenario, start, end in scenarios:
            row: dict[str, Any] = {
                "name": scenario.name,
                "start": scenario.start,
                "end": scenario.end,
                "required": scenario.fail_action == "ABANDON",
            }
            reaches = end >= unseen if unseen is not None else end > source.last_day
            if reaches and not checked:
                kept = f"the days from {unseen}" if unseen is not None else f"the days after {source.last_day}"
                row |= {
                    "state": "kept_aside",
                    "text": f"it reaches into {kept}, which are kept aside until the check on unseen data",
                }
            else:
                period = _whole_period(config, candidate, source.provider, symbols, rates, start, end)
                row |= {"state": "no_prices" if period.plan is None else "tested", "text": period.text}
                if period.plan is not None:
                    testable.append((len(rows), period.plan))
            rows.append(row)
            if row["state"] != "tested":
                on_event(RunEvent("notice", step_id, f"{scenario.name} is not tested: {row['text']}"))

        if testable:
            setup = setup_of(config, candidate, source.provider, rates, symbols)
            progress = Progress(store, step_id, len(testable), on_event)
            with Tries(setup, processes_for(config, len(testable))) as tries:
                done = tries.run(
                    [
                        Try(rows[n]["name"], candidate.run.parameters, plan.first_day, plan.days[-1], with_days=True)
                        for n, plan in testable
                    ],
                    stop_requested,
                    progress,
                )
            if done is None:
                return None
            for (number, plan), tried in zip(testable, done, strict=True):
                curve = np.cumprod(1.0 + np.array([value for _, value in tried.days], dtype=np.float64))
                days = [day for day in plan.days if day >= plan.first_day]
                held = holding_curve(plan.symbols, candidate.form.symbols, days, 1.0, rates, config.risk.base_currency)
                rows[number] |= _figures(tried) | {
                    "lowest_equity": min(1.0, float(curve.min())),
                    "holding_return": held[-1] - 1,
                }
        reasons = stress_shortcomings({"periods": rows}, config)
        return {"periods": rows, "passed": not reasons, "reasons": reasons}

    return _step("stress", request, config, implementations, on_event, stop_requested, work)


# ── Monte Carlo ──────────────────────────────────────────────────────────


def monte_carlo(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Draw likely years from the daily returns and return the ID of the step (R96).

    The returns are those of all unseen days if the source is a check, else
    those of the source run. Raises as ``research_steps.search()``.
    """

    def work(store: ResearchStore, _step_id: str, candidate: Candidate, source: _Source) -> dict[str, Any]:
        run = replace(read_run(config, source.run_id, candidate.name), initial_equity=source.start_equity)
        if source.check is None:
            returns = []
            before = run.initial_equity
            for day, equity in run.equity:
                if before <= 0:
                    msg = f"its capital was lost before {day}, so that day has no return"
                    raise StrategyBacktestError(msg)
                returns.append(equity / before - 1)
                before = equity
        else:
            assert source.check.source_step is not None
            assert source.check.result is not None
            unseen_from = date.fromisoformat(source.check.result["unseen_from"])
            returns = unseen_days(store, source.check.source_step, run, unseen_from).returns
        year = likely_year(returns)
        if year is None:
            msg = f"there are {len(returns)} days, and at least {LEAST_DAYS} are needed to draw likely years"
            raise StrategyBacktestError(msg)
        return {
            "days": len(returns),
            "unseen": source.check is not None,
            "falls": [{"fall": fall, "chance": year.chance_of_fall(fall)} for fall in _FALLS],
            "fall_of_1_in_5": year.fall_reached_by(0.2),
            "fall_of_1_in_100": year.fall_reached_by(0.01),
            "return_worst_5": year.return_at(0.05),
            "return_middle": year.return_at(0.5),
            "return_best_5": year.return_at(0.95),
            "chance_of_loss": year.chance_of_loss,
        }

    return _step("monte_carlo", request, config, implementations, on_event, stop_requested, work)


# ── Correlation ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Comparison:
    """How alike the daily returns of two strategies are."""

    state: str
    """``measured``, ``not_enough_days`` or ``no_variation``."""
    unit: str
    """``days`` or ``weeks``."""
    count: int
    """Shared ones."""
    correlation: float | None


def compare_returns(one: Mapping[date, float], other: Mapping[date, float], *, same_markets: bool) -> Comparison:
    """Correlate the days that both have, or for other markets the weeks (R96).

    A week is compounded from the days of each strategy within the span of days
    that both cover.
    """
    unit = "days" if same_markets else "weeks"
    first: Mapping[Any, float] = one
    second: Mapping[Any, float] = other
    if not same_markets and one and other:
        begin_on, end_on = max(min(one), min(other)), min(max(one), max(other))
        first, second = _weeks(one, begin_on, end_on), _weeks(other, begin_on, end_on)
    shared = sorted(first.keys() & second.keys())
    if len(shared) < LEAST_SHARED:
        return Comparison("not_enough_days", unit, len(shared), None)
    mine = np.array([first[key] for key in shared], dtype=np.float64)
    theirs = np.array([second[key] for key in shared], dtype=np.float64)
    if np.ptp(mine) == 0 or np.ptp(theirs) == 0:
        return Comparison("no_variation", unit, len(shared), None)
    return Comparison("measured", unit, len(shared), float(np.clip(np.corrcoef(mine, theirs)[0, 1], -1, 1)))


def _weeks(returns: Mapping[date, float], begin_on: date, end_on: date) -> dict[tuple[int, int], float]:
    """The return of each ISO week, from the days from *begin_on* to *end_on*."""
    weeks: dict[tuple[int, int], float] = {}
    for day, value in returns.items():
        if begin_on <= day <= end_on:
            week = day.isocalendar()[:2]
            weeks[week] = (1 + weeks.get(week, 0.0)) * (1 + value) - 1
    return weeks


def correlation(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Compare the unseen days with those of every other checked strategy, and return the ID of the step.

    Raises as ``research_steps.search()``. The strategy needs a finished check.
    """

    def refuse(candidate: Candidate, source: _Source) -> None:
        if source.check is None:
            msg = (
                f"the comparison needs the unseen days of a check of {candidate.words}. "
                f"Run `research.py step check {candidate.name}` first"
            )
            raise ValueError(msg)

    def work(store: ResearchStore, step_id: str, candidate: Candidate, source: _Source) -> dict[str, Any] | None:
        assert source.check is not None
        assert source.check.result is not None
        mine = _unseen_returns(config, store, source.check)
        score = source.check.result["score"]
        family = set(store.family(candidate.name))
        newest: list[ResearchStep] = []
        for name in store.strategies_with("check"):
            if name in family:
                continue
            found = next(
                (
                    step
                    for step in store.steps(name)
                    if (step.step, step.status, step.provider) == ("check", "finished", IBKR)
                ),
                None,
            )
            if found is not None:
                newest.append(found)
        trading = _trading(config)
        progress = Progress(store, step_id, len(newest), on_event)
        others = []
        for other in newest:
            if stop_requested():
                return None
            assert other.run_id is not None
            assert other.result is not None
            compared = compare_returns(
                mine,
                _unseen_returns(config, store, other),
                same_markets=_markets(config, source.run_id, candidate.name)
                == _markets(config, other.run_id, other.strategy),
            )
            high = (
                compared.correlation is not None
                and compared.correlation >= config.correlation.thresholds.redundancy_floor
            )
            theirs = other.result["score"]
            others.append(
                {
                    "strategy": other.strategy,
                    "version": other.version,
                    "trading": other.strategy in trading,
                    "state": compared.state,
                    "unit": compared.unit,
                    "count": compared.count,
                    "correlation": compared.correlation,
                    "score": theirs,
                    "high": high,
                    "better": _better(candidate.name, score, other.strategy, theirs) if high else None,
                }
            )
            progress()
        return {"score": score, "others": others}

    return _step("correlation", request, config, implementations, on_event, stop_requested, work, refuse=refuse)


def _unseen_returns(config: SystemConfig, store: ResearchStore, check: ResearchStep) -> dict[date, float]:
    assert check.source_step is not None
    assert check.run_id is not None
    assert check.result is not None
    run = read_run(config, check.run_id, check.strategy)
    return unseen_days(store, check.source_step, run, date.fromisoformat(check.result["unseen_from"])).by_day


def _markets(config: SystemConfig, run_id: str, strategy: str) -> set[str]:
    """The markets of what the strategy traded in the run."""
    with closing(open_read_only(Path(config.storage.strategy_registry_db))) as connection:
        [(symbols,)] = connection.execute(
            "SELECT symbols FROM backtest_strategies WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        )
    return {config.execution.market_of(symbol).name for symbol in json.loads(symbols)}


def _better(one: str, score: float | None, other: str, other_score: float | None) -> str | None:
    """The name with the higher score, or ``None`` if neither is higher."""
    mine = -math.inf if score is None else score
    theirs = -math.inf if other_score is None else other_score
    if mine == theirs:
        return None
    return one if mine > theirs else other


def _trading(config: SystemConfig) -> set[str]:
    """The strategies that have a release in use."""
    store = ReleaseStore(Path(config.storage.strategy_registry_db))
    found = set()
    for name in store.names():
        try:
            found.add(store.get(name).form.strategy)
        except ReleaseError:  # damaged, and then it does not trade
            continue
    return found
