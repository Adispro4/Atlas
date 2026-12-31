"""Decides whether a tested strategy may become a release, and repeats the test of a release after a change.

Nothing here can be skipped by an option. The dashboard shows the same stages
and runs the same commands.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.research_rules import mark_of
from src.backtest.research_steps import (
    evidence,
    flags_of,
    needs_search,
    same_costs,
    shortcomings,
    stress_shortcomings,
    unchanged_since_search,
)
from src.backtest.step_base import read_run, unseen_days_of_check
from src.backtest.strategy_runs import repeat_run
from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
from src.core.definitions import BUILT_FILES
from src.core.drift import Expected, expected_closings
from src.core.errors import StrategyBacktestError
from src.core.releases import (
    Release,
    ReleaseError,
    ReleaseStore,
    TestedForm,
    changes_since,
    same_group,
    settings_today,
    shared_code_hash,
    what_is_open,
)
from src.core.research_store import ResearchStore
from src.core.set_aside import SetAsideStore
from src.data.historical.providers import IBKR
from src.strategy.validation_gate import validate_strategy_source


if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.backtest.research_steps import Evidence
    from src.core.config import SystemConfig


__all__: list[str] = [
    "Examined",
    "Stage",
    "check_stages",
    "examine",
    "promote",
    "recheck",
    "retire",
    "stress_reasons",
]

_ADHOC_MARK = "Auto-generated strategy from ad-hoc backtest config"
_SEARCH_TABLES = ("strategies", "pipeline_runs", "walk_forward_results")
"""Tables of the older engines that show that a strategy's parameters were searched."""

_STEP_WORDS = {"search": "the search", "walk_forward": "the walk-forward", "check": "the check on unseen data"}


@dataclass(frozen=True)
class Stage:
    """One thing that a strategy must have done before it may trade on paper."""

    name: str
    passed: bool
    value: float | str | None
    mark: float | str | None
    """What the value must reach."""
    text: str
    """What to do if it did not pass, or what it means."""


@dataclass(frozen=True)
class _Run:
    """What the database knows about one strategy of a run."""

    run_id: str
    status: str
    form: TestedForm | None
    fingerprint: str | None
    trades: int
    providers: dict[str, str]
    request: dict[str, Any]
    versions: int
    """Different forms of the strategy that have a finished backtest."""
    searched_before: bool
    """Whether an older engine, or a request that says so, searched the parameters of a strategy written as code."""


@dataclass(frozen=True)
class Examined:
    """What ``promote()`` would find, apart from the repeated backtest."""

    name: str
    form: TestedForm | None
    item: Mapping[str, Any]
    """The strategy as the request of the run has it."""
    stages: list[Stage]
    problems: list[str]
    """What the releases and the positions of the account stand against."""
    expected: Expected | None
    """What a release would bring for the drift check. ``None`` without a finished check of this form."""


def check_stages(config: SystemConfig, run_id: str, strategy: str) -> list[Stage]:
    """The stages before paper trading, for the exact form that *run_id* tested.

    ``promote()`` adds one that takes as long as the backtest: it repeats the run.
    """
    return _stages(config, _read_run(config, run_id, strategy))


def examine(config: SystemConfig, run_id: str, strategy: str, *, name: str | None = None) -> Examined:
    """Everything ``promote()`` checks before it repeats the run. Writes nothing.

    Raises ``ReleaseError`` as ``promote()`` does if the name or the run cannot be used.
    """
    _only_to_paper(config)
    name = _release_name(name, strategy)
    run = _read_run(config, run_id, strategy)
    stages = _stages(config, run)
    problems: list[str] = []
    if run.form is not None:
        store = ReleaseStore(Path(config.storage.strategy_registry_db))
        for check in (check_takeover, check_groups):
            try:
                check(config, store, name, run.form)
            except ReleaseError as exc:
                problems.append(str(exc))
    item = next(item for item in run.request["strategies"] if item["name"] == strategy)
    expected = _expected(config, run, run.form)
    return Examined(name=name, form=run.form, item=item, stages=stages, problems=problems, expected=expected)


def promote(
    config: SystemConfig,
    run_id: str,
    strategy: str,
    *,
    name: str | None = None,
    primary_exchange: str = "",
    note: str | None = None,
) -> Release:
    """Make the form of *strategy* that *run_id* tested the release *name*, for paper trading.

    A release in use under that name is replaced, and the new one takes over
    its position. Raises ``ReleaseError`` that says everything that is missing.
    """
    _only_to_paper(config)
    name = _release_name(name, strategy)
    run = _read_run(config, run_id, strategy)
    stages = _stages(config, run)
    if missing := [stage.text for stage in stages if not stage.passed]:
        raise ReleaseError("; ".join(missing))
    assert run.form is not None
    try:
        difference = repeat_run(run_id, strategy, config)
    except StrategyBacktestError as exc:
        difference = str(exc)
    if difference is not None:
        msg = f"run {run_id} does not give the same result when it is repeated: {difference}"
        raise ReleaseError(msg)
    stages.append(Stage("repeated", passed=True, value="identical", mark="identical", text="the same result again"))
    store = ReleaseStore(Path(config.storage.strategy_registry_db))
    check_takeover(config, store, name, run.form)
    check_groups(config, store, name, run.form)
    request = run.request
    item = next(item for item in request["strategies"] if item["name"] == strategy)
    release = Release(
        release_id=secrets.token_hex(6),
        name=name,
        form=run.form,
        run_id=run_id,
        primary_exchange=primary_exchange,
        stages=[asdict(stage) for stage in stages],
        combinations_tried=max(run.versions, item.get("combinations_tried", 1)),
        unseen_from=request.get("unseen_from"),
        note=note,
        expected=_expected(config, run, run.form),
    )
    store.add(release)
    return store.get(name)


def _only_to_paper(config: SystemConfig) -> None:
    """The checks below look at the paper account, so its config must be the one that was given."""
    if config.ibkr.trading_mode == "live":
        msg = "this is the config of the live account. Promote with that of the paper account, then use go-live"
        raise ReleaseError(msg)


def recheck(config: SystemConfig, name: str) -> str | None:
    """Repeat the backtest of a release with today's code and settings, and save the result.

    Returns the first difference, or ``None`` if everything is identical, and
    then the release may open positions again. Raises ``ReleaseError`` if the
    test cannot be repeated.
    """
    return recheck_form(config, ReleaseStore.of(config).get(name))


def recheck_form(config: SystemConfig, release: Release) -> str | None:
    """The same as ``recheck()`` for a *release* that need not be in use in the account of *config*."""
    form = release.form
    settings, code_hash = settings_today(form, config), shared_code_hash(form.source)
    try:
        difference = repeat_run(release.run_id, form.strategy, config)
    except StrategyBacktestError as exc:
        msg = f"the backtest of {release.name} cannot be repeated: {exc}. Test and promote it again"
        raise ReleaseError(msg) from exc
    ReleaseStore.of(config).record_check(release, code_hash, settings, difference)
    return difference


def retire(config: SystemConfig, name: str, reason: str) -> None:
    """Take a release out of use. Raises ``ReleaseError`` while the account holds something under its name."""
    store = ReleaseStore.of(config)
    store.get_id(name)
    positions, orders = _open_in_account(config, name)
    if positions or orders:
        msg = f"{name} still has {_in_words(positions, orders)}. Close them first"
        raise ReleaseError(msg)
    store.retire(name, reason)


def _expected(config: SystemConfig, run: _Run, form: TestedForm | None) -> Expected | None:
    """What the drift check compares the release with (R73, R94).

    ``None`` without a finished run and a finished check of exactly *form*. Raises ``ReleaseError``
    if the saved figures of that check no longer give its unseen days.
    """
    if form is None or run.status != "finished":
        return None
    database = Path(config.storage.strategy_registry_db)
    store = ResearchStore(database)
    check = evidence(store, form).check
    if check is None or check.result is None:
        return None
    try:
        returns = unseen_days_of_check(config, store, check).returns
    except StrategyBacktestError as exc:
        msg = f"the days of check {check.step_id} that were not used to develop it cannot be read: {exc}"
        raise ReleaseError(msg) from exc
    days = [day for day, _ in read_run(config, run.run_id, form.strategy).equity]
    # A closing is a day on which a symbol was sold back, however many trades that took. The saved days
    # are those of the symbol's own market.
    with closing(sqlite3.connect(database)) as connection:
        closed = connection.execute(
            "SELECT DISTINCT symbol, exit_day FROM backtest_trades WHERE run_id = ? AND strategy = ?",
            (run.run_id, form.strategy),
        ).fetchall()
    return Expected(
        returns=returns,
        closings=expected_closings(days, Counter(date.fromisoformat(day) for _, day in closed)),
        slippage_bps=float(config.backtest.default_slippage_bps),
    )


def _release_name(name: str | None, strategy: str) -> str:
    """The name under which it would trade. Raises ``ReleaseError`` if it cannot be one."""
    name = name or strategy
    if len(name) > NAME_MAX_LENGTH or not NAME_PATTERN.match(name):
        msg = f"{name!r} is not a valid name. Use small letters, digits and underscores"
        raise ReleaseError(msg)
    return name


# ── Stages ───────────────────────────────────────────────────────────────────


def _stages(config: SystemConfig, run: _Run) -> list[Stage]:
    form = run.form
    if run.status != "finished" or form is None:
        text = f"run {run.run_id} is {run.status}. Only a finished backtest counts"
        return [Stage("backtest", passed=False, value=run.status, mark="finished", text=text)]
    changed = changes_since(form, config)
    foreign = sorted(symbol for symbol, provider in run.providers.items() if provider != IBKR)
    problem = _problem_with_source(form)
    least = config.backtest.promotion_min_trades
    return [
        Stage(
            "backtest",
            passed=form.fingerprint == run.fingerprint,
            value=run.status,
            mark="finished",
            text="finished" if form.fingerprint == run.fingerprint else f"run {run.run_id} was changed in the database",
        ),
        Stage(
            "current form",
            passed=not changed,
            value="; ".join(changed) or None,
            mark=None,
            text=f"since run {run.run_id}, {' and '.join(changed)}. Test the strategy again"
            if changed
            else "the code and the settings are those of the run",
        ),
        Stage(
            "strategy",
            passed=problem is None,
            value=problem,
            mark=None,
            text=problem or "passes the checks of the strategy interface",
        ),
        Stage(
            "trades",
            passed=run.trades >= least,
            value=run.trades,
            mark=least,
            text=f"the backtest closed {run.trades} trades and needs at least {least}",
        ),
        Stage(
            "prices",
            passed=not foreign,
            value=", ".join(foreign) or None,
            mark="ibkr",
            text=f"the prices of {', '.join(foreign)} are not IBKR's. The last test must use the prices of trading"
            if foreign
            else "IBKR's prices",
        ),
        *_research_stages(config, run, form),
        *_set_aside_stage(config, run, form),
    ]


def _set_aside_stage(config: SystemConfig, run: _Run, form: TestedForm) -> list[Stage]:
    """What Adam has set aside is not promoted (R74). No stage for the others."""
    version = next(item for item in run.request["strategies"] if item["name"] == form.strategy).get("version")
    if version is None:  # written as code
        return []
    decided = SetAsideStore(Path(config.storage.strategy_registry_db)).get(form.strategy, version)
    if decided is None:
        return []
    text = (
        f"version {version} was set aside on {decided.created_at[:10]}: {decided.reason}. "
        f"Take it back first with `research.py define take-back {form.strategy}`"
    )
    return [Stage("set aside", passed=False, value=decided.reason, mark=None, text=text)]


def _research_stages(config: SystemConfig, run: _Run, form: TestedForm) -> list[Stage]:
    """The steps of research that led to exactly this form (R71, R76, R77, R84).

    The run must be the one that the check made. The check must have taken the
    walk-forward of this form, and that one its ranges from the search, so that
    no step can come from other numbers, other rules or other costs.
    """
    store = ResearchStore(Path(config.storage.strategy_registry_db))
    found = evidence(store, form)
    older = [step for step in found.steps if not same_costs(step, config)]
    if older:
        names = " and ".join(_STEP_WORDS[step.step] for step in older)
        costs = f"{names} ran with other costs than those of today. Run the steps again"
    else:
        costs = None
    return [
        _search_stage(config, store, run, form, found),
        _walk_stage(found, form, searched=needs_search(store, form.strategy)),
        _check_stage(config, run, form, found),
        Stage(
            "costs",
            passed=costs is None,
            value=None,
            mark=None,
            text=costs or "commissions and slippage are those of the steps",
        ),
        *_stress_stage(config, store, form),
    ]


def _stress_stage(config: SystemConfig, store: ResearchStore, form: TestedForm) -> list[Stage]:
    """The stress periods that the config requires. No stage if it requires none, because they only inform then."""
    reasons = stress_reasons(config, store, form)
    if reasons is None:
        return []
    text = " ".join(reasons) or "every required period was survived"
    return [Stage("stress periods", passed=not reasons, value=None, mark=None, text=text)]


def stress_reasons(config: SystemConfig, store: ResearchStore, form: TestedForm) -> list[str] | None:
    """Why the stress periods that the config requires are not survived by *form*. ``None`` if it requires none."""
    if not any(scenario.fail_action == "ABANDON" for scenario in config.stress_test.scenarios):
        return None
    tested = next(
        (
            step.result
            for step in store.steps(form.strategy)
            if (step.step, step.status, step.provider) == ("stress", "finished", IBKR)
            and step.fingerprint == form.fingerprint
            and same_costs(step, config)
        ),
        None,
    )
    reasons = stress_shortcomings(tested, config)
    if tested is None:
        reasons.append(f"Run `research.py step stress {form.strategy}`.")
    return reasons


def _search_stage(config: SystemConfig, store: ResearchStore, run: _Run, form: TestedForm, found: Evidence) -> Stage:
    """No flag for luck, if numbers of the strategy were ever tried over ranges."""

    def stage(problem: str | None, text: str = "", value: str | None = "searched") -> Stage:
        return Stage("search", passed=problem is None, value=value, mark="no flag", text=problem or text)

    if run.searched_before:
        return stage(
            "its parameters were searched by an engine that does not follow the rules of live trading. Build the "
            "strategy from components and search there"
        )
    if not needs_search(store, form.strategy):
        return stage(None, "not needed, because no ranges of numbers were tried", value="no search")
    if found.search is None:
        return stage("numbers of it were tried over ranges, so it needs a walk-forward with the ranges of a search")
    if not unchanged_since_search(form, found.search):
        return stage(
            f"the code or a setting of Atlas that decides trades has changed since search {found.search.step_id}. "
            "Search again"
        )
    if flags := flags_of(store, found.search, form.parameters, config):
        return stage(f"its numbers look like luck in search {found.search.step_id}: {'; '.join(flags)}")
    return stage(None, f"search {found.search.step_id} shows no sign of luck")


def _walk_stage(found: Evidence, form: TestedForm, *, searched: bool) -> Stage:
    passed = found.walk is not None and (found.search is not None or not searched)
    return Stage(
        "walk-forward",
        passed=passed,
        value=None if found.walk is None else found.walk.step_id,
        mark=None,
        text=f"finished in step {found.walk.step_id}"
        if found.walk is not None and passed
        else f"there is no finished walk-forward of exactly this form{' with the ranges of its search' if searched else ''}. "
        f"Run `research.py step walk-forward {form.strategy}`",
    )


def _check_stage(config: SystemConfig, run: _Run, form: TestedForm, found: Evidence) -> Stage:
    """The score over all unseen days, and money made on the last ones."""
    check = found.check

    def stage(problem: str | None, value: float | None = None, mark: float | None = None) -> Stage:
        return Stage("unseen data", passed=problem is None, value=value, mark=mark, text=problem or "it passed")

    if check is None or check.result is None:
        return stage(
            f"there is no finished check on unseen data of exactly this form. Run `research.py step check {form.strategy}`"
        )
    score = check.result["score"]
    mark = mark_of(check.result["versions"], config.backtest.least_confidence)
    if problems := shortcomings(check.result, config):
        return stage(f"the check on unseen data did not pass: {' '.join(problems)}", score, mark)
    if check.run_id != run.run_id:
        return stage(f"run {run.run_id} is not the one of the check. Promote run {check.run_id}", score, mark)
    return stage(None, score, mark)


def _problem_with_source(form: TestedForm) -> str | None:
    """Why live trading would refuse the strategy itself."""
    if _ADHOC_MARK in form.source:
        return "it was generated by the ad-hoc builder, which live trading does not support"
    result = validate_strategy_source(form.source, f"{form.strategy}.py", form.parameters)
    if not result.is_valid:
        errors = [violation.description for violation in result.violations if violation.severity == "ERROR"]
        return f"the strategy breaks the rules for strategies: {'; '.join(errors)}"
    return None


def _read_run(config: SystemConfig, run_id: str, strategy: str) -> _Run:
    database = Path(config.storage.strategy_registry_db)
    if not database.exists():
        msg = f"there is no run {run_id}: {database} does not exist"
        raise ReleaseError(msg)
    with closing(sqlite3.connect(database)) as connection:
        tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        run = (
            connection.execute(
                "SELECT status, request, release_id FROM backtest_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if "backtest_runs" in tables
            else None
        )
        if run is None:
            msg = f"there is no run {run_id}"
            raise ReleaseError(msg)
        if run[2] is not None:
            msg = f"run {run_id} repeats what release {run[2]} traded. Only a backtest can be promoted"
            raise ReleaseError(msg)
        status, request = run[0], json.loads(run[1])
        if strategy not in {item["name"] for item in request["strategies"]}:
            msg = f"run {run_id} did not test {strategy}"
            raise ReleaseError(msg)
        row = connection.execute(
            "SELECT form, fingerprint FROM backtest_strategies WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        ).fetchone()
        [(trades,)] = connection.execute(
            "SELECT COUNT(*) FROM backtest_trades WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        )
        providers = dict(
            connection.execute("SELECT symbol, provider FROM backtest_symbols WHERE run_id = ?", (run_id,)).fetchall()
        )
        [(versions,)] = connection.execute(
            "SELECT COUNT(DISTINCT fingerprint) FROM backtest_strategies WHERE strategy = ?", (strategy,)
        )
        searched = any(
            connection.execute(f"SELECT 1 FROM {table} WHERE strategy_name = ? LIMIT 1", (strategy,)).fetchone()  # noqa: S608
            for table in _SEARCH_TABLES
            if table in tables
        )
    form = TestedForm.from_json(row[0]) if row else None
    item = next(item for item in request["strategies"] if item["name"] == strategy)
    return _Run(
        run_id=run_id,
        status=status,
        form=form,
        fingerprint=row[1] if row else None,
        trades=trades,
        providers={s: p for s, p in providers.items() if form and s in {*form.symbols, *form.extra_symbols}},
        request=request,
        versions=versions,
        searched_before=item.get("file") not in BUILT_FILES and (searched or item.get("combinations_tried", 1) > 1),
    )


# ── Positions under the name ─────────────────────────────────────────────────


def check_takeover(config: SystemConfig, store: ReleaseStore, name: str, form: TestedForm) -> None:
    """Refuse a release that could not look after the position of the one that it replaces."""
    if name not in store.names():
        return
    try:
        old = store.get(name).form
    except ReleaseError:  # damaged, so nothing is known about it
        old = None
    if old is not None and old.kind == form.kind and set(old.symbols) <= set(form.symbols):
        return
    positions, orders = _open_in_account(config, name)
    if orders or set(positions) - set(form.symbols) or (positions and (old is None or old.kind != form.kind)):
        msg = (
            f"{name} still has {_in_words(positions, orders)}, which the new release would not look after. "
            "Close them first, or use another name with --as"
        )
        raise ReleaseError(msg)


def check_groups(config: SystemConfig, store: ReleaseStore, name: str, form: TestedForm) -> None:
    """Refuse a second fund that holds the same thing.

    Every position belongs to a release in use, so this covers positions too.
    """
    symbols = {"it": form.symbols}
    for other in store.names():
        if other != name:
            try:
                symbols[other] = store.get(other).form.symbols
            except ReleaseError:  # damaged, and then it does not trade
                continue
    for other, traded in symbols.items():
        if pair := same_group(form.symbols, traded, config.execution):
            msg = (
                f"{pair[0]} holds the same as {pair[1]}, which {other} trades. An account trades only one of them. "
                f"Test the strategy with {pair[1]}, or retire {other} first"
                if other != "it"
                else f"{pair[0]} holds the same as {pair[1]}, and an account trades only one of them"
            )
            raise ReleaseError(msg)


def _open_in_account(config: SystemConfig, name: str) -> tuple[dict[str, float], int]:
    return what_is_open(name, Path(config.storage.live_state_db), Path(config.storage.audit_db))


def _in_words(positions: dict[str, float], orders: int) -> str:
    parts = [f"{quantity:g} {symbol}" for symbol, quantity in positions.items()]
    if orders:
        parts.append(f"{orders} working order{'s' if orders > 1 else ''}")
    return ", ".join(parts)
