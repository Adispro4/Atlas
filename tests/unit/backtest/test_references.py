"""The check of the reference runs, on real saved runs of the strategy backtest."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest
import time_machine

from src.backtest.daily_fills import CommissionRule
from src.backtest.references import check_references, check_run
from src.core.backtest_references import MAX_NOTE, ReferenceStore
from src.core.backtest_results import BacktestStore
from tests.unit.backtest.test_strategy_runs import SINGLE, TODAY, Folder, buyer


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=False):
        yield


@pytest.fixture
def folder(tmp_path: Path) -> Folder:
    made = Folder(tmp_path)
    made.bars("AAA")
    made.bars("BBB")
    made.rates()
    return made


def run(folder: Folder) -> str:
    run_id, ended = folder.run(buyer())
    assert ended == "finished", folder.events[-1].text
    return run_id


def change_open(folder: Folder, symbol: str, day: str, by: float) -> None:
    """Change the opening price of one stored day."""
    bars = folder.store.read(symbol, "STK", "1 day")
    assert bars is not None
    bars.loc[pd.Timestamp(day, tz="UTC"), "open"] += by
    shutil.rmtree(folder.root / "historical" / "STK" / symbol)
    folder.store.write(bars, symbol, "STK", "1 day")


def check(folder: Folder, *run_ids: str, stop: int | None = None) -> tuple[list[dict[str, Any]], Any]:
    """The events and the report. *stop* is how many runs are checked before the stop."""
    events: list[dict[str, Any]] = []
    asked = iter(range(10**6))
    report = check_references(
        folder.settings(),
        list(run_ids),
        on_event=events.append,
        stop_requested=lambda: stop is not None and next(asked) >= stop,
    )
    return events, report


def test_a_repeat_on_the_same_code_and_prices_is_the_same(folder: Folder) -> None:
    run_id = run(folder)
    ReferenceStore(folder.database).add(run_id, "  the first one  ")

    events, report = check(folder)

    assert report.outcomes == {run_id: "same"}
    assert [event["kind"] for event in events] == ["started", "progress", "finished"]
    result = events[1]["result"]
    assert (result["figures"], result["signals"], result["orders"], result["daily_values"]) == ([], 0, 0, 0)
    assert result["trades"] == {"only_saved": [], "only_today": [], "different": []}
    assert result["causes"] == []
    saved = ReferenceStore(folder.database).get(run_id)
    assert saved is not None
    assert (saved.note, saved.result, saved.checked_at is not None) == ("the first one", result, True)
    assert len(folder.rows("SELECT * FROM backtest_runs")) == 1  # a check saves no run


def test_later_days_of_prices_change_nothing(folder: Folder) -> None:
    run_id, _ = folder.run(buyer(), end=date(2026, 3, 6))
    ReferenceStore(folder.database).add(run_id)
    folder.bars("AAA", last=date(2026, 3, 16))

    assert check_run(run_id, folder.settings())["outcome"] == "same"


def test_a_changed_price_is_named_with_the_trades_that_differ(folder: Folder) -> None:
    run_id = run(folder)
    ReferenceStore(folder.database).add(run_id)
    saved = BacktestStore(folder.database).run(run_id)
    trade = BacktestStore(folder.database).trades(run_id)[0]
    change_open(folder, "AAA", trade["entry_day"], 0.25)

    events, report = check(folder)

    assert report.outcomes == {run_id: "differs"}
    assert events[-1]["kind"] == "failed"
    result = events[1]["result"]
    assert result["changed_prices"] == ["AAA"]
    assert "The stored prices of AAA have changed since the run." in result["causes"]
    different = result["trades"]["different"]
    assert different
    assert "Entry price" in [item["name"] for item in different[0]["differences"]]
    assert {(f["name"], f["currency"]) for f in result["figures"]} >= {("Final equity", "GBP"), ("Return", "USD")}
    assert result["orders"] > 0
    assert BacktestStore(folder.database).run(run_id) == saved  # the saved run does not change


def test_changed_code_is_named_as_the_cause(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = run(folder)
    ReferenceStore(folder.database).add(run_id)
    real = CommissionRule.commission
    monkeypatch.setattr(
        CommissionRule, "commission", lambda self, quantity, price: real(self, quantity, price) + Decimal(1)
    )

    result = check_run(run_id, folder.settings())

    assert result["outcome"] == "differs"
    assert result["changed_prices"] == []
    assert result["causes"] == [
        "The stored prices are those of the run, so the code or a setting of Atlas has changed."
    ]
    names = {item["name"] for item in result["trades"]["different"][0]["differences"]}
    assert {"Commission in GBP", "Commission in USD"} <= names


def test_the_strategy_text_of_the_run_is_used_and_not_its_file(folder: Folder) -> None:
    run_id = run(folder)
    folder.write_strategy("buyer", SINGLE.replace("10.0", "20.0"))

    assert check_run(run_id, folder.settings())["outcome"] == "same"


def test_a_run_that_cannot_be_repeated_is_a_result(folder: Folder) -> None:
    run_id = run(folder)
    other, _ = folder.run(buyer(symbol="BBB"))
    store = ReferenceStore(folder.database)
    store.add(run_id)
    store.add(other)
    shutil.rmtree(folder.root / "historical" / "STK" / "AAA")

    events, report = check(folder)

    assert report.outcomes == {run_id: "failed", other: "same"}
    by_run = {event["reference"]: event for event in events if event["kind"] == "progress"}
    assert "no daily bars of AAA" in by_run[run_id]["result"]["reason"]
    assert "1 of 2 reference runs differs or could not be repeated" in events[-1]["text"]
    found = store.get(run_id)
    assert found is not None
    assert found.result is not None
    assert found.result["outcome"] == "failed"


def test_a_stop_leaves_the_other_runs_unchecked(folder: Folder) -> None:
    store = ReferenceStore(folder.database)
    store.add(run(folder))
    store.add(run(folder))
    first = store.all()[0].run_id

    events, report = check(folder, stop=1)

    assert report.stopped
    assert report.outcomes == {first: "same"}
    assert events[-1]["kind"] == "stopped"
    assert [item.checked_at is None for item in store.all()] == [False, True]


def test_only_the_named_runs_are_checked(folder: Folder) -> None:
    first, second = run(folder), run(folder)
    ReferenceStore(folder.database).add(first)
    ReferenceStore(folder.database).add(second)

    _, report = check(folder, second)

    assert list(report.outcomes) == [second]
    with pytest.raises(ValueError, match="not a reference run: nothing"):
        check(folder, "nothing")


def test_without_reference_runs_the_check_says_so(folder: Folder) -> None:
    events, report = check(folder)

    assert (report.outcomes, report.stopped) == ({}, False)
    assert events[-1] == {"kind": "finished", "text": "There are no reference runs."}
    assert not folder.database.exists()


def test_only_a_finished_run_that_is_no_replay_can_be_a_reference(folder: Folder) -> None:
    store = ReferenceStore(folder.database)
    with pytest.raises(ValueError, match="there is no run abc"):
        store.add("abc")
    stopped, _ = folder.run(buyer(), stop=lambda: True)
    with pytest.raises(ValueError, match="is not finished"):
        store.add(stopped)
    replay = run(folder)
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_runs SET release_id = 'r1' WHERE run_id = ?", (replay,))
    with pytest.raises(ValueError, match="release traded"):
        store.add(replay)
    finished = run(folder)
    with pytest.raises(ValueError, match="at most"):
        store.add(finished, "x" * (MAX_NOTE + 1))
    assert store.all() == []


def test_marking_again_keeps_the_note_unless_there_is_a_new_one(folder: Folder) -> None:
    run_id = run(folder)
    store = ReferenceStore(folder.database)
    store.add(run_id, "one")
    check(folder)
    store.add(run_id)
    found = store.get(run_id)
    assert found is not None
    assert (found.note, found.result is not None) == ("one", True)
    store.add(run_id, "two")
    assert store.get(run_id).note == "two"  # type: ignore[union-attr]
    assert store.remove(run_id)
    assert not store.remove(run_id)
    assert store.all() == []
