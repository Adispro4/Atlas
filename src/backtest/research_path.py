"""Where each built strategy stands on the path from idea to live (R69, R74).

It only reads, and judges nothing itself: every mark comes from the functions
that already judge, so that the pages, the commands and the promotion agree.
The design is in section 11 of ``docs/specs/dashboard/spec.md``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.cycle import done_backtest, done_robustness, done_walk_forward
from src.backtest.evaluation import MaxDrawdownEvaluator, SharpeRatioEvaluator
from src.backtest.promotion import check_stages, stress_reasons
from src.backtest.research_rules import mark_of
from src.backtest.research_steps import (
    costs_unchanged,
    covering_search,
    evidence,
    failed_marks,
    flags_of,
    needs_search,
    same_costs,
    shortcomings,
    unchanged_since_search,
)
from src.backtest.step_base import StepRequest, candidate_of, open_store
from src.backtest.strategy_runs import StrategyBacktestRequest, period_figures
from src.core.criteria import LOW_WALK_EFFICIENCY
from src.core.definitions import DefinitionStore
from src.core.errors import StrategyBacktestError
from src.core.releases import (
    ReleaseError,
    ReleaseStore,
    TestedForm,
    changes_since,
    open_read_only,
    why_no_entries,
)
from src.core.set_aside import SetAsideStore
from src.data.historical.providers import IBKR


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.backtest.promotion import Stage
    from src.backtest.step_base import Candidate, TestedRun
    from src.core.config import SystemConfig
    from src.core.definitions import StoredDefinition
    from src.core.research_store import ResearchStep, ResearchStore


__all__: list[str] = ["as_json", "strategy_paths"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_STEPS = ("build", "backtest", "search", "check", "robustness", "promote", "paper", "promote_live", "drift")
_ROBUSTNESS = ("costs", "stress", "monte_carlo", "correlation")
_ROBUSTNESS_WORDS = {
    "costs": "the run with doubled costs",
    "stress": "the stress periods",
    "monte_carlo": "Monte Carlo",
    "correlation": "the comparison with other strategies",
}
_READ_ERRORS = (ValueError, KeyError, TypeError, OSError, sqlite3.Error, ReleaseError, StrategyBacktestError)
"""What a strategy that is broken, or written by hand, can raise when it is read."""


def strategy_paths(
    config: SystemConfig, names: Sequence[str], version: int | None, *, implementations: Path
) -> list[dict[str, Any]]:
    """One entry for each of *names*, or for every built strategy that is not deleted if there are none.

    A strategy that cannot be read gets a ``problem`` instead of its path. Raises
    ``ValueError`` for a name or version that there is not.
    """
    database = Path(config.storage.strategy_registry_db)
    definitions = DefinitionStore(database)
    wanted = list(names) or definitions.names()
    for name in names:
        if (implementations / f"{name}.py").exists() and not definitions.versions(name):
            continue  # written as code, and said so in its entry
        if not _is_there(definitions, name, version):
            msg = f"there is no strategy {name}" if version is None else f"there is no version {version} of {name}"
            raise ValueError(msg)
    found = []
    for name in wanted:
        try:
            found.append(_path_of(config, name, version, implementations))
        except _READ_ERRORS as exc:
            logger.warning("The path of %s cannot be read: %s", name, exc, extra=_DOMAIN)
            found.append(_unreadable(name, version, str(exc)))
    return found


def _is_there(definitions: DefinitionStore, name: str, version: int | None) -> bool:
    try:
        return definitions.get(name, version) is not None
    except (ValueError, TypeError):  # it is there, and its entry says why it cannot be read
        return True


def _unreadable(name: str, version: int | None, problem: str) -> dict[str, Any]:
    return {
        "strategy": name,
        "version": version,
        "versions_tested": None,
        "state": None,
        "reason": None,
        "releases": [],
        "steps": [],
        "next": None,
        "problem": problem,
    }


# ── What is known of one strategy ────────────────────────────────────────


@dataclass
class _Step:
    """One of the nine steps while it is put together."""

    state: str = "open"
    text: str = ""
    link: dict[str, str] | None = None
    criteria: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class _Known:
    """What is read once and used by several steps."""

    config: SystemConfig
    store: ResearchStore
    candidate: Candidate
    stored: StoredDefinition
    check: ResearchStep | None
    """The finished check of exactly this form."""
    newest_check: ResearchStep | None
    """The newest finished check of this version on IBKR's prices, also of an older form."""
    stages: list[Stage]
    """The stages before paper trading for the run of the check. Empty without one."""
    needs_search: bool
    covering: ResearchStep | None
    walk: ResearchStep | None
    done_run: TestedRun | None

    @property
    def name(self) -> str:
        return self.candidate.name

    @property
    def version(self) -> int:
        return self.stored.version

    @property
    def check_run(self) -> str | None:
        return None if self.check is None else self.check.run_id


def _read(config: SystemConfig, name: str, version: int | None, implementations: Path) -> _Known:
    candidate = candidate_of(config, StepRequest(strategy=name, version=version), implementations)
    stored = candidate.stored
    if stored is None:
        msg = f"{name} is written as code, and this path covers only strategies built from components"
        raise ValueError(msg)
    store = open_store(config)
    check = evidence(store, candidate.form).check
    newest = next(
        (
            step
            for step in store.steps(name)
            if (step.step, step.status, step.provider, step.version) == ("check", "finished", IBKR, stored.version)
        ),
        None,
    )
    stages = [] if check is None or check.run_id is None else check_stages(config, check.run_id, name)
    return _Known(
        config=config,
        store=store,
        candidate=candidate,
        stored=stored,
        check=check,
        newest_check=newest,
        stages=stages,
        needs_search=needs_search(store, name),
        covering=covering_search(store, stored),
        walk=done_walk_forward(store, config, candidate, None),
        done_run=done_backtest(config, candidate, None),
    )


def _path_of(config: SystemConfig, name: str, version: int | None, implementations: Path) -> dict[str, Any]:
    known = _read(config, name, version, implementations)
    releases, all_retired = _releases(known)
    in_use = [item for item in releases if item["retired_at"] is None and item["same_form"]]
    level = next((item["level"] for item in in_use if item["level"] == "live"), None) or (
        in_use[0]["level"] if in_use else None
    )
    reason = None if in_use else _why_set_aside(known, all_retired)

    if level is not None:
        state = "live" if level == "live" else "on_paper"
    elif reason is not None:
        state = "set_aside"
    elif known.stages and all(stage.passed for stage in known.stages):
        state = "ready"
    else:
        state = "tested" if known.done_run is not None else "draft"

    steps = {
        "build": _Step("done", f"Version {known.version} is saved.", criteria=[]),
        "backtest": _backtest_step(known),
        "search": _search_step(known),
        "check": _check_step(known),
        "robustness": _robustness_step(known),
        "promote": _promote_step(known, state),
        **_trading_steps(releases, level),
    }
    if state != "set_aside":
        for name_of_step in _STEPS:
            if steps[name_of_step].state in ("outdated", "failed"):
                break  # nothing after it comes next, and it says why
            if steps[name_of_step].state == "open":
                steps[name_of_step].state = "next"
                break

    return {
        "strategy": name,
        "version": known.version,
        "versions_tested": known.store.versions_tested(name),
        "state": state,
        "reason": reason if state == "set_aside" else None,
        "releases": releases,
        "steps": [
            {
                "step": key,
                "state": steps[key].state,
                "criteria": steps[key].criteria or [],
                "text": steps[key].text,
                "link": steps[key].link,
            }
            for key in _STEPS
        ],
        "next": _next(known, state, reason, steps),
    }


# ── Releases and what is set aside ───────────────────────────────────────


def _releases(known: _Known) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Every release in use of the strategy, or else the newest retired one.

    The second value is that retired one, with its ``version``, if no release is in use.
    """
    database = Path(known.config.storage.strategy_registry_db)
    with closing(open_read_only(database)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'strategy_releases'").fetchone():
            return [], None
        rows = connection.execute(
            "SELECT release_id, name, level, form, run_id, created_at, retired_at, retired_reason "
            "FROM strategy_releases ORDER BY retired_at DESC, created_at DESC, rowid DESC"
        ).fetchall()
    store = ReleaseStore(database)
    in_use: list[dict[str, Any]] = []
    retired: list[tuple[dict[str, Any], str]] = []
    for release_id, name, level, form, run_id, since, retired_at, retired_reason in rows:
        try:
            traded = TestedForm.from_json(form).strategy
        except (TypeError, ValueError):  # damaged, and then it counts for the strategy of its name
            traded = name
        if traded != known.name:
            continue
        entry: dict[str, Any] = {
            "name": name,
            "id": release_id,
            "level": level,
            "since": since,
            "same_form": False,
            "no_entries": None,
            "retired_at": retired_at,
            "retired_reason": retired_reason,
        }
        if retired_at is None:
            try:
                release = store.get(name)
                entry["same_form"] = release.form.fingerprint == known.candidate.form.fingerprint
                entry["no_entries"] = why_no_entries(store, release, known.config)
            except ReleaseError as exc:
                entry["no_entries"] = str(exc)
            in_use.append(entry)
        else:
            entry["same_form"] = form == known.candidate.form.to_json()
            retired.append((entry, run_id))
    in_use = [*_live_releases(known), *in_use]
    if in_use or not retired:
        return in_use, None
    newest, _ = retired[0]
    versions = [_version_of_run(database, run_id, known.name) for _, run_id in retired]
    return [newest], newest | {"version": max(versions)}


def _live_releases(known: _Known) -> list[dict[str, Any]]:
    """Those that the live account uses. Whether they may open positions there depends on its own config."""
    store = ReleaseStore(Path(known.config.storage.strategy_registry_db), "live")
    found = []
    for name in store.names():
        try:
            release = store.get(name)
        except ReleaseError as exc:
            if name != known.name:
                continue
            problem: str | None = str(exc)
            release_id, since, same_form = store.get_id(name), store.since(name), False
        else:
            if release.form.strategy != known.name:
                continue
            same_form = release.form.fingerprint == known.candidate.form.fingerprint
            release_id, since, problem = release.release_id, release.created_at, None
        found.append(
            {
                "name": name,
                "id": release_id,
                "level": "live",
                "since": since,
                "same_form": same_form,
                "no_entries": problem,
                "retired_at": None,
                "retired_reason": None,
            }
        )
    return found


def _version_of_run(database: Path, run_id: str, strategy: str) -> int:
    """The version of the strategy that the run tested. Raises ``ValueError``."""
    with closing(open_read_only(database)) as connection:
        row = connection.execute("SELECT request FROM backtest_runs WHERE run_id = ?", (run_id,)).fetchone()
    for item in [] if row is None else json.loads(row[0])["strategies"]:
        if item["name"] == strategy and item.get("version") is not None:
            return int(item["version"])
    msg = f"the run {run_id} of a retired release does not say which version of {strategy} it tested"
    raise ValueError(msg)


def _why_set_aside(known: _Known, retired: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """By Adam's decision, by a retirement, or by the check on unseen data."""
    database = Path(known.config.storage.strategy_registry_db)
    decided = SetAsideStore(database).get(known.name, known.version)
    if decided is not None:
        return {"text": decided.reason, "at": decided.created_at, "by": decided.created_by, "can_take_back": True}
    if retired is not None:
        newest = DefinitionStore(database).versions(known.name)[0].version
        if newest <= retired["version"]:
            return {
                "text": retired["retired_reason"],
                "at": retired["retired_at"],
                "by": "operator",
                "can_take_back": False,
            }
    check = known.newest_check
    if check is None or check.result is None:
        return None
    failed = failed_marks(check.result, known.config)
    if not failed or "trades" in failed:  # too few trades are no proof against the strategy
        return None
    return {"text": " ".join(failed.values()), "at": check.finished_at, "by": "check", "can_take_back": False}


# ── The steps ────────────────────────────────────────────────────────────


def _criterion(
    text: str, value: str | None, mark: str | None, passed: bool | None, *, required: bool = True
) -> dict[str, Any]:
    return {"text": text, "value": value, "mark": mark, "passed": passed, "required": required}


def _what_changed(known: _Known, fingerprint: str, settings: Mapping[str, Any]) -> str:
    """What is different today from when a run or step with *fingerprint* and *settings* was made."""
    database = Path(known.config.storage.strategy_registry_db)
    with closing(open_read_only(database)) as connection:
        row = (
            connection.execute(
                "SELECT form FROM backtest_strategies WHERE fingerprint = ? LIMIT 1", (fingerprint,)
            ).fetchone()
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'backtest_strategies'").fetchone()
            else None
        )
    changes = [] if row is None else changes_since(TestedForm.from_json(row[0]), known.config)
    if not costs_unchanged(settings, known.config):
        changes.append("the commissions or the slippage have changed")
    return " and ".join(changes) or "the code or a setting of Atlas that decides its trades has changed"


def _outdated(known: _Known, fingerprint: str, settings: Mapping[str, Any]) -> _Step:
    return _Step("outdated", f"It was done with this version, but {_what_changed(known, fingerprint, settings)}.")


def _older_backtest(known: _Known) -> tuple[str, str, Mapping[str, Any]] | None:
    """ID, fingerprint and settings of the newest backtest to develop this version, of whatever form."""
    database = Path(known.config.storage.strategy_registry_db)
    with closing(open_read_only(database)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'backtest_runs'").fetchone():
            return None
        rows = connection.execute(
            "SELECT r.run_id, s.fingerprint, r.settings, r.request FROM backtest_runs r "
            "JOIN backtest_strategies s ON s.run_id = r.run_id "
            "WHERE r.status = 'finished' AND r.release_id IS NULL AND s.strategy = ? "
            "ORDER BY r.created_at DESC, r.rowid DESC",
            (known.name,),
        ).fetchall()
    for run_id, fingerprint, settings, text in rows:
        request = StrategyBacktestRequest.model_validate_json(text)
        if request.develop and any(
            (item.name, item.version) == (known.name, known.version) for item in request.strategies
        ):
            return run_id, fingerprint, json.loads(settings)
    return None


def _backtest_step(known: _Known) -> _Step:
    least = f"at least {known.config.backtest.promotion_min_trades}"
    finished = "Backtest on the rules of live trading"
    run = known.done_run
    if run is None:
        older = _older_backtest(known)
        criteria = [
            _criterion(finished, None, None, None),
            _criterion("Closed trades", None, least, None),
        ]
        if older is None:
            return _Step("open", "This version has not been backtested yet.", criteria=criteria)
        step = _outdated(known, older[1], older[2])
        step.link, step.criteria = {"kind": "run", "id": older[0]}, criteria
        return step
    trades = next(stage for stage in check_stages(known.config, run.run_id, known.name) if stage.name == "trades")
    return _Step(
        "done" if trades.passed else "failed",
        "The backtest is finished." if trades.passed else f"{trades.text[0].upper()}{trades.text[1:]}.",
        {"kind": "run", "id": run.run_id},
        [
            _criterion(finished, "finished", None, passed=True),
            _criterion("Closed trades", str(trades.value), least, trades.passed),
        ],
    )


def _older(known: _Known, *names: str) -> ResearchStep | None:
    """The newest finished step of this version and one of *names* that today's form or costs no longer match."""
    return next(
        (
            step
            for step in known.store.steps(known.name)
            if step.step in names
            and (step.status, step.provider, step.version) == ("finished", IBKR, known.version)
            and (step.fingerprint != known.candidate.form.fingerprint or not same_costs(step, known.config))
        ),
        None,
    )


def _as_outdated(known: _Known, old: ResearchStep, criteria: list[dict[str, Any]]) -> _Step:
    step = _outdated(known, old.fingerprint, old.settings)
    step.link, step.criteria = {"kind": "step", "id": old.step_id}, criteria
    return step


def _search_is_current(known: _Known) -> bool:
    """Whether the search that covers this version ran with the code, settings and costs of today."""
    return (
        known.covering is not None
        and unchanged_since_search(known.candidate.form, known.covering)
        and same_costs(known.covering, known.config)
    )


def _search_step(known: _Known) -> _Step:
    """Step 3: the search, if numbers were tried over ranges, and the walk-forward."""
    walk = known.walk
    found = None if walk is None else "finished"
    criteria = [_criterion("Walk-forward", found, None, None if walk is None else True)]
    link = None if walk is None else {"kind": "step", "id": walk.step_id}
    older_walk = None if walk is not None else _older(known, "walk_forward")
    if known.needs_search:
        return _searched_step(known, criteria, link, older_walk)
    if older_walk is not None:
        return _as_outdated(known, older_walk, criteria)
    no_search = "No ranges of numbers were tried, so no search is needed."
    if walk is None:
        return _Step("open", f"{no_search} Walk-forward is still needed.", link, criteria)
    return _Step("done", f"{no_search} Walk-forward is finished.", link, criteria)


def _searched_step(
    known: _Known,
    criteria: list[dict[str, Any]],
    link: dict[str, str] | None,
    older_walk: ResearchStep | None,
) -> _Step:
    """Step 3 of a strategy whose numbers were tried over ranges."""
    covering = known.covering
    luck = "No sign of luck among the neighbouring numbers"
    flags = (
        flags_of(known.store, covering, known.candidate.run.parameters, known.config)
        if covering is not None and _search_is_current(known)
        else None
    )
    words = None if flags is None else "no flag"
    if flags:
        words = f"{len(flags)} flag{'s' if len(flags) > 1 else ''}"
    criteria.insert(0, _criterion(luck, words, "no flag", None if flags is None else not flags))
    if covering is None:
        return _Step("open", "Numbers of it were tried over ranges, so this version needs a search.", criteria=criteria)
    link = link or {"kind": "step", "id": covering.step_id}
    if flags is None:
        return _as_outdated(known, covering, criteria)
    if flags:
        return _Step("failed", f"The numbers look like luck: {'; '.join(flags)}.", link, criteria)
    if known.walk is not None:
        return _Step("done", "The search and the walk-forward are finished.", link, criteria)
    if older_walk is not None:
        return _as_outdated(known, older_walk, criteria)
    return _Step("open", "The search shows no sign of luck. Walk-forward is still needed.", link, criteria)


def _check_criteria(known: _Known, checked: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    settings = known.config.backtest
    failed = {} if checked is None else failed_marks(checked, known.config)
    versions = known.store.versions_tested(known.name) if checked is None else checked["versions"]
    score = None if checked is None else checked["score"]
    turnover = None if checked is None else checked["turnover"]

    def passed(mark: str) -> bool | None:
        return None if checked is None else mark not in failed

    criteria = [
        _criterion(
            "Closed trades on unseen days",
            None if checked is None else str(checked["trades"]),
            f"at least {settings.least_unseen_trades}",
            passed("trades"),
        ),
        _criterion(
            "Confidence score on unseen days",
            None if score is None else f"{score:.2%}",
            f"at least {mark_of(versions, settings.least_confidence):.2%}",
            passed("score"),
        ),
        _criterion(
            "Result of the unseen days after costs",
            None if checked is None else f"{checked['unseen_return']:.2%}",
            "above 0%",
            passed("unseen_return"),
        ),
    ]
    if known.candidate.form.kind == "universe":
        criteria.append(
            _criterion(
                "Times a year the whole capital is exchanged",
                None if turnover is None else f"{turnover:.1f}",
                f"at most {settings.most_yearly_turnover:g}",
                passed("turnover"),
            )
        )
    return criteria


def _check_step(known: _Known) -> _Step:
    check = known.newest_check
    if check is None or check.result is None:
        return _Step("open", "The unseen days have not been checked.", criteria=_check_criteria(known, None))
    link = {"kind": "step", "id": check.step_id}
    criteria = _check_criteria(known, check.result)
    current = check.fingerprint == known.candidate.form.fingerprint and same_costs(check, known.config)
    if reasons := shortcomings(check.result, known.config):
        text = " ".join(reasons)
        if not current:
            text += f" Since this check, {_what_changed(known, check.fingerprint, check.settings)}."
        return _Step("failed", text, link, criteria)
    if not current:
        step = _outdated(known, check.fingerprint, check.settings)
        step.link, step.criteria = link, criteria
        return step
    assert check.run_id is not None
    # Its run, not the step: that run is the one that can be promoted.
    return _Step("done", "The check on unseen data passed.", {"kind": "run", "id": check.run_id}, criteria)


def _done_robustness(known: _Known, name: str) -> ResearchStep | None:
    """The step *name* of this form that began at the run of its check."""
    if known.check_run is None:
        return None
    return done_robustness(known.store, known.config, known.candidate, name, known.check_run)


def _wanted_robustness(config: SystemConfig) -> list[str]:
    return [name for name in _ROBUSTNESS if name != "stress" or config.stress_test.scenarios]


def _part_figures(known: _Known) -> tuple[dict[str, float | None], dict[str, float | None]] | None:
    """The figures of the run of the check on the first days and on the unseen ones."""
    check = known.check
    if check is None or check.run_id is None or check.result is None:
        return None
    assert check.first_day is not None
    assert check.last_day is not None
    unseen = date.fromisoformat(check.result["unseen_from"])
    if not check.first_day < unseen <= check.last_day:
        return None
    database = Path(known.config.storage.strategy_registry_db)
    currency = known.config.risk.base_currency
    parts = []
    for first, last in ((check.first_day, unseen - timedelta(days=1)), (unseen, check.last_day)):
        found = period_figures(database, check.run_id, currency, first, last, known.name)
        if found is None:
            return None
        parts.append(found["strategy"])
    return parts[0], parts[1]


def _warnings(known: _Known) -> list[dict[str, Any]]:
    """The marks of step 5 that inform: walk-forward, the unseen days against the first ones, and likeness."""
    config = known.config
    thresholds = config.backtest.evaluator_thresholds
    walk = known.walk
    efficiency = None if walk is None or walk.result is None else walk.result["overall"].get("efficiency")
    found = [
        _criterion(
            "Walk-forward efficiency",
            None if efficiency is None else f"{efficiency:.2f}",
            f"at least {LOW_WALK_EFFICIENCY:.2f}",
            None if efficiency is None else efficiency >= LOW_WALK_EFFICIENCY,
            required=False,
        )
    ]
    parts = _part_figures(known)
    for key, words, mark, evaluator, shown in (
        (
            "sharpe",
            "Sharpe ratio on unseen days against the first days",
            f"at most {thresholds.get('sharpe_degradation_limit', 0.35):.0%} lower",
            SharpeRatioEvaluator(thresholds.get("sharpe_degradation_limit", 0.35)),
            "{:.2f}".format,
        ),
        (
            "max_drawdown",
            "Largest fall on unseen days against the first days",
            f"at most {thresholds.get('max_drawdown_ratio_limit', 1.5):g} times as large",
            MaxDrawdownEvaluator(thresholds.get("max_drawdown_ratio_limit", 1.5)),
            lambda value: f"{abs(value):.1%}",
        ),
    ):
        first, unseen = (None, None) if parts is None else (parts[0][key], parts[1][key])
        known_both = first is not None and unseen is not None
        found.append(
            _criterion(
                words,
                f"{shown(unseen)} on unseen days, {shown(first)} before" if known_both else None,
                mark,
                not evaluator.evaluate({key: first}, {key: unseen}) if known_both else None,
                required=False,
            )
        )
    compared = _done_robustness(known, "correlation")
    value, passed = None, None
    if compared is not None and compared.result is not None:
        others = compared.result["others"]
        measured = [item for item in others if item["correlation"] is not None]
        if measured:
            closest = max(measured, key=lambda item: item["correlation"])
            value = f"{closest['correlation']:.2f} with {closest['strategy']}"
            passed = not any(item["high"] for item in others)
        else:
            value = "no strategy to compare with"
    found.append(
        _criterion(
            "Likeness to the closest other strategy",
            value,
            f"below {config.correlation.thresholds.redundancy_floor:.2f}",
            passed,
            required=False,
        )
    )
    return found


def _information(known: _Known) -> list[dict[str, Any]]:
    """What doubled costs and Monte Carlo say, without a mark."""
    costs = _done_robustness(known, "costs")
    value = None
    if costs is not None and costs.result is not None:
        doubled = costs.result["doubled"]
        value = f"return {doubled['total_return']:.2%}"
    drawn = _done_robustness(known, "monte_carlo")
    fall = None
    if drawn is not None and drawn.result is not None:
        fall = f"a fall of {abs(drawn.result['fall_of_1_in_100']):.0%} in 1 of 100 years"
    return [
        _criterion("Result with doubled costs", value, None, None, required=False),
        _criterion("Likely years drawn from its days", fall, None, None, required=False),
    ]


def _robustness_step(known: _Known) -> _Step:
    criteria = [*_information(known), *_warnings(known)]
    reasons = stress_reasons(known.config, known.store, known.candidate.form)
    if reasons is not None:
        tested = _done_robustness(known, "stress") is not None
        criteria.insert(
            0,
            _criterion(
                "Required stress periods",
                None if not tested and reasons else ("survived" if not reasons else "not survived"),
                "survived",
                None if not tested and reasons else not reasons,
            ),
        )
    done = {name: _done_robustness(known, name) for name in _wanted_robustness(known.config)}
    newest = next((step for step in reversed(list(done.values())) if step is not None), None)
    link = None if newest is None else {"kind": "step", "id": newest.step_id}
    if reasons and done.get("stress") is not None:
        return _Step("failed", " ".join(reasons), link, criteria)
    missing = [name for name, step in done.items() if step is None]
    if not missing:
        return _Step("done", "All robustness steps are finished. They inform only.", link, criteria)
    if (older := _older(known, *missing)) is not None:
        return _as_outdated(known, older, criteria)
    words = ", ".join(_ROBUSTNESS_WORDS[name] for name in missing)
    return _Step("open", f"Not done yet: {words}.", link, criteria)


def _stage_words(stage: Stage) -> str:
    """A stage of the promotion as a line of the page, without the marks around a command."""
    return f"{stage.name[0].upper()}{stage.name[1:]}: {stage.text}".replace("`", "")


def _promote_step(known: _Known, state: str) -> _Step:
    criteria = [_criterion(_stage_words(stage), None, None, stage.passed) for stage in known.stages]
    link = None if known.check_run is None else {"kind": "run", "id": known.check_run}
    if state in ("on_paper", "live"):
        return _Step("done", "It is promoted.", link, criteria)
    if state == "ready":
        return _Step("open", "It can be promoted to paper trading.", link, criteria)
    return _Step("open", "It can be promoted when the steps before are passed.", link, criteria)


def _trading_steps(releases: Sequence[Mapping[str, Any]], level: str | None) -> dict[str, _Step]:
    """Paper, live and drift. What ``live.py`` measured is in its own database, and the trading pages show it."""
    since = next(
        (
            item["since"]
            for item in releases
            if item["retired_at"] is None and item["same_form"] and item["level"] == level
        ),
        None,
    )
    paper = _Step("open", "Paper trading has not started.", criteria=[])
    live = _Step("open", "It is not trading live.", criteria=[])
    drift = _Step("open", "It begins with paper trading.", criteria=[])
    if level is not None:
        text = "After each close, Atlas compares it with its backtest. The Overview asks you if it has fallen too far."
        drift = _Step("done", text, criteria=[])
    if level == "paper":
        paper.text = f"Released for paper trading since {str(since)[:10]}."
    elif level == "live":
        paper = _Step("done", "It was tested on paper.", criteria=[])
        live = _Step("done", f"Released for live trading since {str(since)[:10]}.", criteria=[])
    return {
        "paper": paper,
        "promote_live": live,
        "drift": drift,
    }


# ── What to do now ───────────────────────────────────────────────────────


def _do(action: str, text: str) -> dict[str, str]:
    return {"action": action, "text": text}


def _next(known: _Known, state: str, reason: Mapping[str, Any] | None, steps: Mapping[str, _Step]) -> dict[str, str]:
    if state in ("on_paper", "live"):
        return _do("wait", "It is released for trading. Nothing to do now.")
    if state == "set_aside":
        assert reason is not None
        back = "Take it back, or make a new version." if reason["can_take_back"] else "To go on, make a new version."
        return _do("new_version", f"It is set aside. {back}")
    if state != "ready" and (action := _next_before_promotion(known, steps)) is not None:
        return action
    for name in _wanted_robustness(known.config):
        if _done_robustness(known, name) is None:
            return _do(name, f"Next is {_ROBUSTNESS_WORDS[name]}. It informs you before you promote.")
    return _after_research(known, state, steps)


def _after_research(known: _Known, state: str, steps: Mapping[str, _Step]) -> dict[str, str]:
    """What to do when every step is done."""
    if state == "ready":
        return _do("promote", "Promote it to paper trading.")
    if steps["robustness"].state == "failed":
        return _do("new_version", "A required stress period was not survived. Change it in a new version.")
    missing = ". ".join(_stage_words(stage) for stage in known.stages if not stage.passed)
    return _do("check", f"It cannot be promoted yet. {missing}")


def _next_before_promotion(known: _Known, steps: Mapping[str, _Step]) -> dict[str, str] | None:
    """The first of backtest, search, walk-forward and check that is still to do, if any."""
    backtest, search, check = steps["backtest"], steps["search"], steps["check"]
    found = None
    if backtest.state == "failed":
        found = _do("new_version", "It closes too few trades. Change the rules in a new version.")
    elif backtest.state != "done":
        if backtest.state != "outdated" and not known.stored.idea.strip():
            found = _do("idea", "Say in one sentence why this strategy should make money.")
        else:
            found = _do("backtest", "Backtest it on the days to develop.")
    elif search.state == "failed":
        found = _do("new_version", "Its numbers look like luck. Change it in a new version.")
    elif known.needs_search and not _search_is_current(known):
        found = _do("search", "Search the ranges of its numbers.")
    elif known.walk is None:
        found = _do("walk_forward", "Run walk-forward.")
    elif check.state == "failed":
        found = _do("new_version", "There are not enough trades to judge it. Use a longer period or more symbols.")
    elif check.state != "done":
        found = _do("check", "Check it on the unseen days.")
    return found


def as_json(paths: Sequence[Mapping[str, Any]], criteria: Sequence[Any], changes: Sequence[Any]) -> dict[str, Any]:
    """The answer of ``research.py path``."""
    return {
        "ok": True,
        "strategies": list(paths),
        "criteria": {"today": [asdict(item) for item in criteria], "changes": [asdict(item) for item in changes]},
    }
