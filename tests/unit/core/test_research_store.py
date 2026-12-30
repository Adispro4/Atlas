"""The saved steps of research, and the days that are kept aside."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from src.backtest.strategy_runs import RunStore, StrategyBacktestRequest, StrategyRun
from src.core.definitions import DefinitionStore, StoredDefinition
from src.core.research_store import NewStep, ResearchDay, ResearchPeriods, ResearchStore, ResearchTry


if TYPE_CHECKING:
    from pathlib import Path


DAY = date(2025, 6, 2)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "research" / "registry.sqlite"
    definitions = DefinitionStore(path)
    for name, copied_from in (("dip", None), ("copy", "dip 1"), ("other", None)):
        definitions.save(StoredDefinition(name, 0, "single", "KO", "daily", {"name": name}, copied_from=copied_from))
    return path


def new_step(strategy: str = "dip", **values: Any) -> NewStep:
    fields: dict[str, Any] = {
        "strategy": strategy,
        "version": 1,
        "step": "search",
        "fingerprint": "f",
        "parameters": {"name": strategy},
        "symbol": "KO",
        "schedule": "daily",
        "provider": "ibkr",
        "start": date(2025, 1, 2),
        "settings": {"risk": {}},
        "code_version": None,
        "created_by": "operator",
        "batch": None,
    }
    return NewStep(**fields | values)


def finish(store: ResearchStore, step_id: str, last_day: date = DAY, **values: Any) -> None:
    store.finish(step_id, result={"a": 1}, first_day=date(2025, 1, 2), last_day=last_day, **values)


def tried(number: int) -> ResearchTry:
    return ResearchTry(number, (number,), {"long.close_after": number}, 0.1, 1.0, -0.2, 3, 0.9)


def test_reading_creates_nothing(tmp_path: Path) -> None:
    database = tmp_path / "none" / "registry.sqlite"
    store = ResearchStore(database)

    assert (store.get("x"), store.steps("dip"), store.tries("x"), store.days("x")) == (None, [], [], [])
    assert (store.versions_tested("dip"), store.develop_starts("dip", 1), store.family("dip")) == (0, [], ["dip"])
    assert ResearchPeriods(database).unseen_from("dip") is None
    assert not database.parent.exists()


def test_a_step_is_saved_with_its_tries_and_days(database: Path) -> None:
    store = ResearchStore(database)
    step_id = store.begin(new_step(source_step="abc", batch="ideas"))
    store.progress(step_id, 0.5, run_id="run1")
    store.progress(step_id, 0.6)

    step = store.get(step_id)
    assert step is not None
    assert (len(step_id), step.status, step.progress, step.run_id) == (12, "running", 0.6, "run1")
    assert (step.start, step.first_day, step.result, step.source_step, step.batch) == (
        date(2025, 1, 2), None, None, "abc", "ideas",
    )  # fmt: skip

    finish(store, step_id, tries=[tried(2), tried(1)], days=[ResearchDay(1, DAY, 0.01)])

    step = store.get(step_id)
    assert step is not None
    assert (step.status, step.result, step.last_day, step.progress) == ("finished", {"a": 1}, DAY, 1)
    assert store.tries(step_id) == [tried(1), tried(2)]
    assert store.days(step_id) == [ResearchDay(1, DAY, 0.01)]


def test_a_step_is_saved_whole_or_not_at_all(database: Path) -> None:
    store = ResearchStore(database)
    step_id = store.begin(new_step())

    with pytest.raises(sqlite3.IntegrityError):
        finish(store, step_id, tries=[tried(1), tried(1)])

    step = store.get(step_id)
    assert step is not None
    assert (step.status, step.result, store.tries(step_id)) == ("running", None, [])


@pytest.mark.parametrize(("status", "error"), [("failed", "no prices"), ("stopped", None)])
def test_a_step_without_results_is_closed(database: Path, status: Any, error: str | None) -> None:
    store = ResearchStore(database)
    step_id = store.begin(new_step())

    store.close(step_id, status, error)

    step = store.get(step_id)
    assert step is not None
    assert (step.status, step.error, step.result) == (status, error, None)


def test_steps_of_a_strategy_and_of_its_family_come_newest_first(database: Path) -> None:
    store = ResearchStore(database)
    first, second = store.begin(new_step()), store.begin(new_step("copy"))
    store.begin(new_step("other"))

    assert [step.step_id for step in store.steps("dip")] == [first]
    assert store.family("copy") == ["copy", "dip"]
    assert [step.step_id for step in store.steps(*store.family("dip"))] == [second, first]


def add_run(
    database: Path, strategy: str, last_day: date, parameters: dict[str, Any], status: str = "finished",
    release_id: str | None = None,
) -> None:  # fmt: skip
    runs = RunStore(database)
    request = StrategyBacktestRequest(strategies=[StrategyRun(name=strategy, symbol="KO")], start=date(2025, 1, 2))
    run_id = runs.begin(request, {}, release_id)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE backtest_runs SET status = ?, last_day = ? WHERE run_id = ?",
            (status, last_day.isoformat(), run_id),
        )
        connection.execute(
            "INSERT INTO backtest_strategies (run_id, position, strategy, parameters, symbols, schedule) "
            "VALUES (?, 0, ?, ?, ?, 'daily')",
            (run_id, strategy, json.dumps(parameters), json.dumps(["KO"])),
        )


def test_versions_are_the_different_candidates_of_the_strategy_and_its_copies(database: Path) -> None:
    add_run(database, "dip", DAY, {"name": "dip", "days": 3})
    add_run(database, "dip", DAY, {"name": "dip", "days": 3})  # the same again
    add_run(database, "copy", DAY, {"name": "copy", "days": 3})  # the same rules under another name
    add_run(database, "copy", DAY, {"name": "copy", "days": 4})
    add_run(database, "dip", DAY, {"name": "dip", "days": 5}, status="failed")
    add_run(database, "dip", DAY, {"name": "dip", "days": 6}, release_id="r")
    add_run(database, "other", DAY, {"name": "other", "days": 7})

    store = ResearchStore(database)

    assert (store.versions_tested("dip"), store.versions_tested("copy"), store.versions_tested("other")) == (2, 2, 1)


def test_the_day_is_set_once_and_belongs_to_the_copies_too(database: Path) -> None:
    periods = ResearchPeriods(database)

    assert periods.set("copy", DAY) == DAY
    assert periods.set("dip", date(2025, 8, 1)) == DAY
    assert periods.unseen_from("dip") == periods.unseen_from("copy") == DAY
    assert periods.unseen_from("other") is None


def test_the_day_can_be_changed_while_nothing_showed_it(database: Path) -> None:
    periods = ResearchPeriods(database)
    periods.change("dip", DAY)  # none was set
    periods.set("dip", date(2025, 8, 1))
    assert periods.unseen_from("dip") == DAY
    add_run(database, "copy", date(2025, 5, 30), {"name": "copy"})
    add_run(database, "dip", date(2025, 9, 1), {"name": "dip"}, status="failed")
    add_run(database, "other", date(2025, 9, 1), {"name": "other"})

    periods.change("copy", date(2025, 5, 31))
    assert periods.unseen_from("dip") == date(2025, 5, 31)

    with pytest.raises(ValueError, match="of copy has shown the days up to 2025-05-30"):
        periods.change("dip", date(2025, 5, 30))  # the run has seen that very day
    assert periods.unseen_from("dip") == date(2025, 5, 31)
    periods.change("dip", date(2025, 12, 1))


def test_what_a_step_showed_cannot_become_unseen_either(database: Path) -> None:
    store = ResearchStore(database)
    finish(store, store.begin(new_step("copy")), last_day=DAY)
    store.begin(new_step())  # still running, so it has shown nothing

    with pytest.raises(ValueError, match="step .* of copy has shown"):
        ResearchPeriods(database).change("dip", DAY)
    ResearchPeriods(database).change("dip", date(2025, 6, 3))
