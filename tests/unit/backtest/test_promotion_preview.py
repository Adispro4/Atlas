"""The dry run of a promotion: it says what ``promote()`` would do, and writes nothing."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest import promotion
from src.backtest.promotion import promote
from src.backtest.promotion_preview import preview
from src.core.releases import ReleaseError, ReleaseStore
from src.data.historical.metadata import MetadataIndex
from tests.unit.backtest.research_lab import START, Lab
from tests.unit.backtest.test_promotion import account, change, ready, settings, tuned, with_parameters
from tests.unit.backtest.test_research_steps import check, walk
from tests.unit.backtest.test_strategy_runs import SINGLE, TODAY, UNIVERSE, Folder, buyer


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from src.core.config import SystemConfig


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=False):
        yield


@pytest.fixture
def folder(tmp_path: Path) -> Folder:
    made = Folder(tmp_path)
    made.write_strategy("buyer", with_parameters(SINGLE))
    made.write_strategy("pair", with_parameters(UNIVERSE))
    made.bars("AAA")
    made.bars("BBB")
    made.rates()
    metadata = MetadataIndex(tmp_path.resolve() / "historical" / "metadata.sqlite")
    for symbol in ("AAA", "BBB"):
        metadata.update_last_downloaded(symbol, "STK", "SMART", "USD", "1 day", datetime(2026, 3, 16, tzinfo=UTC))
    metadata.close()
    return made


def refusal(config: SystemConfig, run_id: str, strategy: str, name: str | None = None) -> str:
    """What ``promote()`` says."""
    with pytest.raises(ReleaseError) as refused:
        promote(config, run_id, strategy, name=name)
    return str(refused.value)


def said(config: SystemConfig, run_id: str, strategy: str, name: str | None = None) -> list[str]:
    """What the dry run says is in the way."""
    found = preview(config, run_id, strategy, name=name)
    missing = "; ".join(stage["text"] for stage in found["stages"] if stage["passed"] is False)
    return [*([missing] if missing else []), *found["problems"]]


def contents(folder: Folder) -> dict[str, bytes]:
    """Every file of the folder, apart from the log and the files that reading a database in WAL mode makes."""
    return {
        str(path): path.read_bytes()
        for path in folder.root.rglob("*")
        if path.is_file() and "logs" not in path.parts and not path.name.endswith(("-shm", "-wal"))
    }


@pytest.mark.parametrize(
    ("strategy", "name", "run"),
    [
        ("buyer", "Bad Name", None),
        ("buyer", "x" * 65, None),
        ("buyer", None, "unknown"),
        ("nobody", None, None),
    ],
)
def test_where_promote_cannot_start_the_dry_run_says_the_same(
    folder: Folder, strategy: str, name: str | None, run: str | None
) -> None:
    run_id = run or ready(folder)
    config = settings(folder)

    with pytest.raises(ReleaseError) as refused:
        preview(config, run_id, strategy, name=name)

    assert str(refused.value) == refusal(config, run_id, strategy, name)


def test_without_a_database_and_for_the_run_of_a_release(folder: Folder) -> None:
    config = settings(folder)
    with pytest.raises(ReleaseError, match="does not exist"):
        preview(config, "abc", "buyer")
    run_id = ready(folder)
    change(folder, "UPDATE backtest_runs SET release_id = 'r1'")

    with pytest.raises(ReleaseError) as refused:
        preview(config, run_id, "buyer")

    assert str(refused.value) == refusal(config, run_id, "buyer")


@pytest.mark.parametrize(
    "sql",
    ["UPDATE backtest_runs SET status = 'failed'", "UPDATE backtest_strategies SET fingerprint = 'other'"],
)
def test_a_missing_stage_is_the_reason_that_promote_gives(folder: Folder, sql: str) -> None:
    run_id = ready(folder)
    change(folder, sql)
    config = settings(folder)

    found = preview(config, run_id, "buyer")

    assert found["can_promote"] is False
    assert said(config, run_id, "buyer")[0] == refusal(config, run_id, "buyer")


def test_without_the_research_steps(folder: Folder) -> None:
    run_id, _ = folder.run()
    config = settings(folder)

    found = preview(config, run_id, "buyer")

    assert found["can_promote"] is False
    assert said(config, run_id, "buyer") == [refusal(config, run_id, "buyer")]
    assert found["stages"][-1] == {
        "name": "repeated",
        "passed": None,
        "value": None,
        "mark": "identical",
        "text": "done when you promote",
    }


def test_a_position_that_the_new_release_would_not_look_after(folder: Folder) -> None:
    promote(settings(folder), ready(folder), "buyer")
    account(folder, AAA=5)
    other = ready(folder, buyer(symbol="BBB"))
    config = settings(folder)

    found = preview(config, other, "buyer")

    assert found["can_promote"] is True
    assert found["problems"] == [refusal(config, other, "buyer")]
    assert found["holds"] == {"positions": {"AAA": 5.0}, "orders": 0}


def test_an_account_that_cannot_be_read(folder: Folder) -> None:
    promote(settings(folder), ready(folder), "buyer")
    (folder.root / "state.sqlite").write_bytes(b"not a database")
    other = ready(folder, buyer(symbol="BBB"))
    config = settings(folder)

    found = preview(config, other, "buyer")

    assert found["problems"] == [refusal(config, other, "buyer")]
    assert "cannot be read" in found["holds"]["problem"]


def test_a_second_fund_of_a_group(folder: Folder) -> None:
    promote(settings(folder), ready(folder), "buyer")
    folder.listings = {"AAA": {"group": "SP500"}, "BBB": {"group": "SP500"}}
    other = ready(folder, buyer(symbol="BBB"))
    config = settings(folder)

    found = preview(config, other, "buyer", name="second")

    assert found["problems"] == [refusal(config, other, "buyer", name="second")]


def test_it_writes_nothing_and_does_not_repeat_the_backtest(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    promote(settings(folder), ready(folder), "buyer")
    account(folder, AAA=5)
    run_id = ready(folder)
    config = settings(folder)

    def repeated(*_args: object) -> None:
        pytest.fail("the dry run repeated the backtest")

    monkeypatch.setattr(promotion, "repeat_run", repeated)
    before = contents(folder)

    preview(config, run_id, "buyer")

    assert contents(folder) == before


def test_what_will_trade_in_words(folder: Folder) -> None:
    run_id = ready(folder, tuned(parameters={"share": 0.05}, schedule="weekly"), unseen_from=date(2026, 3, 1))

    found = preview(settings(folder), run_id, "tuned", name="tuned_aaa")

    assert (found["name"], found["kind"], found["schedule"]) == ("tuned_aaa", "single", "weekly")
    assert (found["symbols"], found["extra_symbols"]) == (["AAA"], ["BBB"])
    assert found["replaces"] is None
    assert found["holds"] is None  # the account has never run
    assert found["in_portfolio"] == {"listed": False, "weight": None}
    assert found["description"] == ["It is written as code and has no description."]
    assert found["conditions"] is None
    assert {one["text"] for one in found["settings"]} == {
        "Worst entry price against the last close",
        "Worst price of an entry that waits for a level, against that level",
        "Set aside for a gap if such an entry has no worst price",
        "Largest daily move of a price before it is not believed",
        "Day of the weekly decision",
    }


def test_the_docstring_of_a_strategy_written_as_code_describes_it(folder: Folder) -> None:
    described = with_parameters(SINGLE).replace(
        "    class Parameters", '    """Buys every day."""\n\n    class Parameters'
    )
    folder.write_strategy("buyer", described)

    assert preview(settings(folder), ready(folder), "buyer")["description"] == ["Buys every day."]


def test_what_differs_from_the_release_that_it_replaces(folder: Folder) -> None:
    release = promote(settings(folder), ready(folder, tuned()), "tuned")
    same = preview(settings(folder), ready(folder, tuned()), "tuned")["replaces"]
    assert (same["release_id"], same["run_id"], same["differences"]) == (
        release.release_id,
        release.run_id,
        ["the same form"],
    )

    other = ready(folder, tuned(parameters={"share": 0.05}, schedule="weekly"))
    differences = preview(settings(folder), other, "tuned")["replaces"]["differences"]

    assert "Number share: 0.05, was 0.5" in differences
    assert "Decides: weekly, was daily" in differences
    promote(settings(folder), ready(folder), "buyer")
    moved = preview(settings(folder), ready(folder, buyer(symbol="BBB")), "buyer")["replaces"]["differences"]
    assert "Traded symbols: BBB, was AAA" in moved


def test_a_damaged_release_cannot_be_compared(folder: Folder) -> None:
    promote(settings(folder), ready(folder), "buyer")
    change(folder, "UPDATE strategy_releases SET form = '{}'")

    found = preview(settings(folder), ready(folder), "buyer")["replaces"]

    assert found["differences"] == ["It was changed in the database, so it cannot be compared."]


def test_a_built_strategy_is_described_and_compared_by_its_fields(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    lab.change(lambda _day: True, lambda count: 1.004**count)
    metadata = MetadataIndex(tmp_path / "historical" / "metadata.sqlite")
    for symbol in ("AAA", "BBB"):
        metadata.update_last_downloaded(symbol, "STK", "SMART", "USD", "1 day", datetime(2026, 3, 16, tzinfo=UTC))
    metadata.close()
    lab.backtest |= {"least_confidence": 0.5, "least_unseen_trades": 1}
    with time_machine.travel(TODAY, tick=True):
        walk(lab, start=START)
        done = check(lab)
        assert done.run_id is not None

        found = preview(lab.config(), done.run_id, "dip")

        assert found["can_promote"], found["stages"]
        assert found["version"] == 1
        assert found["description"][0] == "Trades AAA and decides after each close."
        assert (found["conditions"], found["numbers"] > 0) == (1, True)

        promote(lab.config(), done.run_id, "dip")
        with closing(sqlite3.connect(lab.database)) as connection:
            [(form,)] = connection.execute("SELECT form FROM strategy_releases").fetchall()
        assert ReleaseStore(lab.database).get("dip").form.to_json() == form
        again = preview(lab.config(), done.run_id, "dip")
    assert again["replaces"]["differences"] == ["the same form"]


def test_two_strategies_of_one_run_have_each_their_own_preview(folder: Folder) -> None:
    run_id = ready(folder, buyer(weight=0.5), tuned(weight=0.5))
    config = settings(folder)

    found: list[dict[str, Any]] = [preview(config, run_id, name) for name in ("buyer", "tuned")]

    assert [item["strategy"] for item in found] == ["buyer", "tuned"]
