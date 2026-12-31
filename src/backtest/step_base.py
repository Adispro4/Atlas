"""What every step of research shares: its request, the exact form that it is about, and how it is saved.

The steps are in ``research_steps.py`` and ``robustness.py``.
"""

from __future__ import annotations

import json
import logging
import math
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.backtest.strategy_runs import (
    RunEvent,
    StrategyBacktestRequest,
    StrategyRun,
    code_version_of_atlas,
    load_symbols,
    plan_run,
    run_settings,
    source_reader,
    tested_form,
)
from src.backtest.tries import Setup, process_count
from src.core.currency import MissingRateError
from src.core.definitions import DefinitionStore, StoredDefinition
from src.core.errors import StrategyBacktestError
from src.core.releases import open_read_only
from src.core.research_store import NewStep, ResearchDay, ResearchStore
from src.data.historical.providers import IBKR, check_provider, provider_root
from src.strategy.building import check_draft
from src.strategy.ranges import Range


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from src.backtest.strategy_runs import RunPlan, StoredSymbol
    from src.core.config import SystemConfig
    from src.core.currency import ExchangeRates
    from src.core.releases import TestedForm
    from src.core.research_store import ResearchStep


__all__: list[str] = [
    "Candidate",
    "Progress",
    "SavedRun",
    "StepRequest",
    "TestedRun",
    "UnseenDays",
    "as_of_today",
    "begin",
    "candidate_of",
    "carry_out",
    "open_store",
    "plan_over",
    "processes_for",
    "read_run",
    "setup_of",
    "stored_bars",
    "tested_in",
    "tested_runs",
    "unseen_days",
    "unseen_days_of_check",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_PROGRESS_SECONDS = 1.0


class StepRequest(BaseModel):
    """What a step is asked to do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: str
    version: int | None = Field(default=None, ge=1)
    """``None``: the newest."""
    run: str | None = None
    """Backtest that tested the strategy, if it is written as code. A step then takes its parameters from there."""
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
class Candidate:
    """The exact form of a strategy that a step is about."""

    run: StrategyRun
    """Its entry in a backtest, with full weight."""
    form: TestedForm
    stored: StoredDefinition | None
    """The saved version. ``None`` for a strategy written as code."""
    bars_needed: int
    """Earlier bars. Only compared between the combinations of one strategy."""

    @property
    def name(self) -> str:
        return self.run.name

    @property
    def words(self) -> str:
        return self.name if self.stored is None else f"{self.name} version {self.stored.version}"

    @property
    def symbols(self) -> set[str]:
        """What it trades or reads."""
        return {*self.form.symbols, *self.form.extra_symbols}

    def with_parameters(self, parameters: Mapping[str, Any], **values: Any) -> StrategyRun:
        """The entry with other *parameters*."""
        return self.run.model_copy(update={"parameters": dict(parameters), **values})


@dataclass(frozen=True)
class SavedRun:
    """What the check needs of the backtest that it made."""

    strategy: str
    fingerprint: str
    initial_equity: float
    """In the base currency, as ``equity``."""
    first_day: date
    last_day: date
    equity: list[tuple[date, float]]
    exit_days: list[date]


def read_run(config: SystemConfig, run_id: str, strategy: str) -> SavedRun:
    database = Path(config.storage.strategy_registry_db)
    with closing(open_read_only(database)) as connection:
        [(initial, first, last)] = connection.execute(
            "SELECT initial_equity, first_day, last_day FROM backtest_runs WHERE run_id = ?", (run_id,)
        )
        [(fingerprint,)] = connection.execute(
            "SELECT fingerprint FROM backtest_strategies WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        )
        equity = connection.execute(
            "SELECT day, equity FROM backtest_equity WHERE run_id = ? AND strategy = ? AND currency = ? ORDER BY day",
            (run_id, strategy, config.risk.base_currency),
        ).fetchall()
        exits = connection.execute(
            "SELECT exit_day FROM backtest_trades WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        ).fetchall()
    return SavedRun(
        strategy=strategy,
        fingerprint=fingerprint,
        initial_equity=initial,
        first_day=date.fromisoformat(first),
        last_day=date.fromisoformat(last),
        equity=[(date.fromisoformat(day), value) for day, value in equity],
        exit_days=[date.fromisoformat(day) for (day,) in exits],
    )


@dataclass(frozen=True)
class TestedRun:
    """A finished backtest of one exact form of a strategy."""

    __test__ = False  # not a test class, although its name begins like one

    run_id: str
    request: StrategyBacktestRequest
    settings: Mapping[str, Any]
    first_day: date
    last_day: date
    start_equity: float
    """Of the strategy in this run, in the base currency."""
    symbols: list[str]
    """What it traded."""


def tested_runs(config: SystemConfig, form: TestedForm) -> list[TestedRun]:
    """The finished backtests that tested exactly *form*, the newest first. Replays of releases are not among them."""
    database = Path(config.storage.strategy_registry_db)
    if not database.exists():
        return []
    with closing(open_read_only(database)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'backtest_runs'").fetchone() is None:
            return []
        rows = connection.execute(
            "SELECT r.run_id, r.request, r.settings, r.first_day, r.last_day, s.metrics, s.symbols "
            "FROM backtest_runs r JOIN backtest_strategies s ON s.run_id = r.run_id "
            "WHERE r.status = 'finished' AND r.release_id IS NULL AND s.strategy = ? AND s.fingerprint = ? "
            "ORDER BY r.created_at DESC, r.rowid DESC",
            (form.strategy, form.fingerprint),
        ).fetchall()
    return [
        TestedRun(
            run_id=run_id,
            request=StrategyBacktestRequest.model_validate_json(request),
            settings=json.loads(settings),
            first_day=date.fromisoformat(first),
            last_day=date.fromisoformat(last),
            start_equity=json.loads(metrics)[config.risk.base_currency]["start_equity"],
            symbols=json.loads(symbols),
        )
        for run_id, request, settings, first, last, metrics, symbols in rows
    ]


def open_store(config: SystemConfig) -> ResearchStore:
    return ResearchStore(Path(config.storage.strategy_registry_db))


def candidate_of(config: SystemConfig, request: StepRequest, implementations: Path) -> Candidate:
    """What the request names, as Atlas and its settings are now. Raises ``ValueError`` if it cannot be used."""
    name, version = request.strategy, request.version
    if request.run is not None:
        run = tested_in(config, request.run, name)
        if run.version is None and version is None:
            return as_of_today(config, run, None, 0, implementations)
        if version not in {None, run.version}:
            msg = f"run {request.run} did not test version {version} of {name}"
            raise ValueError(msg)
        version = run.version
    stored = DefinitionStore(Path(config.storage.strategy_registry_db)).get(name, version)
    if stored is None:
        if (implementations / f"{name}.py").exists():
            msg = f"{name} is written as code. Say with --run which backtest tested it"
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
        version=stored.version,
        symbol=stored.symbol,
        schedule=draft.schedule,
        parameters=dict(stored.definition),
    )
    return as_of_today(config, run, stored, draft.definition.bars_needed, implementations)


def as_of_today(
    config: SystemConfig, run: StrategyRun, stored: StoredDefinition | None, bars_needed: int, implementations: Path
) -> Candidate:
    try:
        form = tested_form(run, source_reader(implementations)(run), config)
    except StrategyBacktestError as exc:
        raise ValueError(str(exc)) from exc
    return Candidate(run, form, stored, bars_needed)


def tested_in(config: SystemConfig, run_id: str, strategy: str) -> StrategyRun:
    """The entry of *strategy* in a finished backtest, with full weight. Raises ``ValueError``."""
    database = Path(config.storage.strategy_registry_db)
    rows: list[tuple[str]] = []
    if database.exists():
        with closing(open_read_only(database)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'backtest_runs'").fetchone():
                rows = connection.execute(
                    "SELECT request FROM backtest_runs WHERE run_id = ? AND status = 'finished' AND release_id IS NULL",
                    (run_id,),
                ).fetchall()
    for (text,) in rows:
        for item in json.loads(text)["strategies"]:
            if item["name"] == strategy:
                return StrategyRun.model_validate(item | {"weight": 1.0, "combinations_tried": 1})
    msg = f"there is no finished backtest {run_id} of {strategy}"
    raise ValueError(msg)


def stored_bars(config: SystemConfig, candidate: Candidate, provider: str) -> dict[str, StoredSymbol]:
    root = provider_root(Path(config.storage.historical_data_path).resolve(), provider)
    return load_symbols(sorted(candidate.symbols), root)


def setup_of(
    config: SystemConfig,
    candidate: Candidate,
    provider: str,
    rates: ExchangeRates,
    symbols: Mapping[str, StoredSymbol],
) -> Setup:
    return Setup(
        config=config,
        strategy=candidate.name,
        file=candidate.run.file or candidate.name,
        symbol=candidate.run.symbol,
        schedule=candidate.run.schedule,
        source=candidate.form.source,
        code_hash=candidate.form.code_hash,
        provider=provider,
        symbols=symbols,
        rates=rates,
    )


def processes_for(config: SystemConfig, runs: int) -> int:
    return min(process_count(config.backtest.search_processes), runs)


class Progress:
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


def begin(
    store: ResearchStore,
    config: SystemConfig,
    candidate: Candidate,
    step: str,
    request: StepRequest,
    start: date,
    *,
    source_step: str | None = None,
) -> str:
    return store.begin(
        NewStep(
            strategy=candidate.name,
            version=candidate.run.version,
            step=step,
            fingerprint=candidate.form.fingerprint,
            parameters=candidate.run.parameters,
            symbol=candidate.run.symbol,
            schedule=candidate.run.schedule,
            provider=request.provider,
            start=start,
            settings=run_settings(config),
            code_version=code_version_of_atlas(),
            created_by=request.created_by,
            batch=request.batch,
            source_step=source_step,
        )
    )


def carry_out(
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


def plan_over(
    config: SystemConfig,
    candidate: Candidate,
    parameters: Mapping[str, Any],
    start: date,
    provider: str,
    symbols: Mapping[str, StoredSymbol],
    *,
    end: date | None = None,
    first_unseen: Callable[[Sequence[date]], date] | None = None,
) -> RunPlan:
    """The run over the days from *start*, which says on which of them the strategy can trade.

    With *first_unseen* it stops before the days that are kept aside.
    """
    request = StrategyBacktestRequest(
        strategies=[candidate.with_parameters(parameters)],
        start=start,
        end=end,
        provider=provider,
        develop=first_unseen is not None,
    )
    return plan_run(
        request,
        config,
        lambda _run: candidate.form.source,
        load=lambda names, _root: {name: symbols[name] for name in names},
        first_unseen=first_unseen,
    )


@dataclass(frozen=True)
class UnseenDays:
    """The daily returns of a strategy on all days that were not used to develop it (R77)."""

    tested: list[ResearchDay]
    """Of the test windows of the walk-forward."""
    kept_aside: list[tuple[date, float]]
    """Of the last part of the period."""

    @property
    def returns(self) -> list[float]:
        """All of them, in the order of the days."""
        return [day.daily_return for day in self.tested] + [value for _, value in self.kept_aside]

    @property
    def by_day(self) -> dict[date, float]:
        """The return of each day."""
        return {day.day: day.daily_return for day in self.tested} | dict(self.kept_aside)


def unseen_days(store: ResearchStore, walk_forward: str, run: SavedRun, unseen_from: date) -> UnseenDays:
    """The days of the step *walk_forward*, and those of *run* from *unseen_from* on.

    Raises ``StrategyBacktestError`` if there are none, if the capital was lost, or if the two overlap.
    """
    before = run.initial_equity
    kept_aside: list[tuple[date, float]] = []
    for day, equity in run.equity:
        if day >= unseen_from:
            if before <= 0:
                msg = f"its capital was lost before {day}, so that day has no return"
                raise StrategyBacktestError(msg)
            kept_aside.append((day, equity / before - 1))
        before = equity
    if not kept_aside:
        msg = f"there are no daily bars from {unseen_from} on. Download the newest prices"
        raise StrategyBacktestError(msg)
    tested = store.days(walk_forward)
    if any(day.day >= unseen_from for day in tested):
        msg = f"the walk-forward has days from {unseen_from} on. Run it again"
        raise StrategyBacktestError(msg)
    return UnseenDays(tested, kept_aside)


def unseen_days_of_check(config: SystemConfig, store: ResearchStore, check: ResearchStep) -> UnseenDays:
    """``unseen_days()`` of a finished check, with the run that the check made."""
    assert check.source_step is not None
    assert check.run_id is not None
    assert check.result is not None
    run = read_run(config, check.run_id, check.strategy)
    return unseen_days(store, check.source_step, run, date.fromisoformat(check.result["unseen_from"]))
