"""What a release brings for the drift check (R73, R94): the unseen days, the closings and the slippage."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pandas as pd
import pytest
import time_machine

from src.backtest.promotion import examine, promote
from src.backtest.promotion_preview import preview
from src.backtest.sessions import sessions_of
from src.backtest.step_base import read_run
from src.core.drift import TRADE_SESSIONS, limits_of
from src.core.markets import US
from src.core.releases import ReleaseError, ReleaseStore
from src.data.historical.metadata import MetadataIndex
from tests.passed_steps import pass_steps
from tests.unit.backtest.test_promotion import change, ready, settings, with_parameters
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
    made.write_strategy("buyer", with_parameters(SINGLE))
    made.bars("AAA", first=date(2025, 1, 2))
    made.bars("BBB", first=date(2025, 1, 2))
    days = sessions_of(US, date(2025, 1, 2), TODAY.date())
    rates = pd.DataFrame(
        dict.fromkeys(("open", "high", "low", "close"), 1.25) | {"volume": 0.0},
        index=pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days]),
    ).astype("float64")
    made.store.write(rates, "GBP.USD", "CASH", "1 day")
    metadata = MetadataIndex(tmp_path.resolve() / "historical" / "metadata.sqlite")
    for symbol in ("AAA", "BBB"):
        metadata.update_last_downloaded(symbol, "STK", "SMART", "USD", "1 day", datetime(2026, 3, 16, tzinfo=UTC))
    metadata.close()
    return made


def long_run(folder: Folder, unseen_from: date = date(2025, 11, 3)) -> str:
    """A run of more than 126 sessions with a passed check over those from *unseen_from* on."""
    run_id, ended = folder.run(start=date(2025, 3, 3))
    assert ended == "finished"
    pass_steps(folder.database, run_id, "buyer", unseen_from=unseen_from.isoformat())
    return run_id


def unseen_returns(folder: Folder, run_id: str, unseen_from: date) -> list[float]:
    run = read_run(settings(folder), run_id, "buyer")
    before, found = run.initial_equity, []
    for day, equity in run.equity:
        if day >= unseen_from:
            found.append(equity / before - 1)
        before = equity
    return found


def test_a_release_keeps_the_unseen_days_the_closings_and_the_slippage(folder: Folder) -> None:
    run_id = long_run(folder)

    release = promote(settings(folder), run_id, "buyer")

    expected = release.expected
    assert expected is not None
    assert len(expected.returns) >= 60
    assert list(expected.returns) == unseen_returns(folder, run_id, date(2025, 11, 3))
    assert expected.closings is not None
    assert 0 < expected.closings[0] <= expected.closings[1]
    assert expected.slippage_bps == settings(folder).backtest.default_slippage_bps
    stored = ReleaseStore(folder.database).get("buyer").expected
    assert stored is not None
    assert list(stored.returns) == list(expected.returns)


def test_a_closing_is_a_symbol_and_a_day_however_many_trades_it_took(folder: Folder) -> None:
    run_id = long_run(folder)
    days = [day for day, _ in read_run(settings(folder), run_id, "buyer").equity]
    change(folder, "DELETE FROM backtest_trades")
    # On the last day: one symbol sold in two parts, and another one. That is two closings, not three rows.
    # Trades of another strategy of the run do not count.
    rows = [(1, "buyer", "AAA"), (2, "buyer", "AAA"), (3, "buyer", "BBB"), (9, "other", "CCC")]
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.executemany(
            "INSERT INTO backtest_trades (run_id, number, strategy, symbol, exit_day) VALUES (?, ?, ?, ?, ?)",
            [(run_id, number, strategy, symbol, days[-1].isoformat()) for number, strategy, symbol in rows],
        )

    expected = examine(settings(folder), run_id, "buyer").expected

    assert expected is not None
    assert len(days) >= 2 * TRADE_SESSIONS
    assert expected.closings == (0, 2)


def test_a_short_backtest_says_nothing_about_closings(folder: Folder) -> None:
    run_id = ready(folder, buyer(), unseen_from=date(2026, 3, 1))

    expected = examine(settings(folder), run_id, "buyer").expected

    assert expected is not None
    assert expected.closings is None
    assert len(expected.returns) < 60


def test_without_a_finished_check_there_is_nothing_to_compare_with(folder: Folder) -> None:
    run_id, _ = folder.run(start=date(2025, 3, 3))

    found = examine(settings(folder), run_id, "buyer")

    assert found.expected is None
    assert preview(settings(folder), run_id, "buyer")["drift"] is None


def test_a_check_of_another_form_does_not_count(folder: Folder) -> None:
    run_id = long_run(folder)
    change(folder, "UPDATE research_steps SET fingerprint = 'other'")

    assert examine(settings(folder), run_id, "buyer").expected is None


def test_a_check_whose_days_cannot_be_read_is_refused(folder: Folder) -> None:
    run_id = long_run(folder)
    change(
        folder, "UPDATE research_steps SET result = replace(result, '2025-11-03', '2027-01-01') WHERE step = 'check'"
    )

    with pytest.raises(ReleaseError, match="cannot be read"):
        examine(settings(folder), run_id, "buyer")


def test_the_dry_run_gives_both_limits_from_the_settings(folder: Folder) -> None:
    run_id = long_run(folder)
    config = settings(folder, drift={"look_share": 0.5, "act_share": 0.05})
    returns = unseen_returns(folder, run_id, date(2025, 11, 3))
    limits = limits_of(returns, 0.5, 0.05)
    assert limits is not None

    drift = preview(config, run_id, "buyer")["drift"]

    assert drift == {
        "look": limits.look,
        "act": limits.act,
        "days": len(returns),
        "look_share": 0.5,
        "act_share": 0.05,
    }
    assert drift["look"] <= drift["act"]


def test_fewer_than_60_unseen_days_give_no_limits(folder: Folder) -> None:
    run_id = long_run(folder, unseen_from=date(2026, 3, 1))

    assert preview(settings(folder), run_id, "buyer")["drift"] is None
