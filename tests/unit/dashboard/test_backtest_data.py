"""Reading the saved backtests, and the figures that the pages work out, against values worked out by hand."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from src.dashboard import backtest_data as data


if TYPE_CHECKING:
    from pathlib import Path


def bars(*days: tuple[str, float, float]) -> pd.DataFrame:
    """Bars from ``(day, high, low)``."""
    return pd.DataFrame(
        {"high": [high for _, high, _ in days], "low": [low for _, _, low in days]},
        index=pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day, _, _ in days]),
    )


def trade(
    side: str = "long", entry: float = 100.0, first: str = "2026-01-02", last: str = "2026-01-06"
) -> dict[str, Any]:
    return {"side": side, "entry_price": entry, "entry_day": first, "exit_day": last}


HELD = bars(
    ("2026-01-01", 200.0, 10.0),  # before the entry, so it does not count
    ("2026-01-02", 103.0, 99.0),
    ("2026-01-05", 108.0, 101.0),
    ("2026-01-06", 104.0, 95.0),
    ("2026-01-07", 300.0, 1.0),  # after the exit
)


def test_excursion_of_a_long_trade_counts_entry_and_exit_day_in_full() -> None:
    found = data.excursion(trade(), HELD)
    assert found is not None
    assert found.best == pytest.approx(0.08)  # 108 against 100
    assert found.worst == pytest.approx(0.05)  # 95 against 100


def test_excursion_of_a_short_trade_is_the_other_way_round() -> None:
    found = data.excursion(trade("short"), HELD)
    assert found is not None
    assert (found.best, found.worst) == (pytest.approx(0.05), pytest.approx(0.08))


def test_excursion_of_one_day_is_never_below_nothing() -> None:
    found = data.excursion(trade(entry=110.0, first="2026-01-02", last="2026-01-02"), HELD)
    assert found is not None
    assert found.best == 0.0
    assert found.worst == pytest.approx(0.1)  # 99 against 110


@pytest.mark.parametrize(
    ("the_trade", "the_bars"),
    [
        (trade(), bars()),
        (trade(first="2025-01-01", last="2025-01-02"), HELD),
        (trade(entry=0.0), HELD),
        (trade(), bars(("2026-01-02", float("nan"), float("nan")))),
    ],
)
def test_excursion_without_bars_or_price_is_none(the_trade: dict[str, Any], the_bars: pd.DataFrame) -> None:
    assert data.excursion(the_trade, the_bars) is None


DAYS = ["2025-11-27", "2025-11-28", "2025-12-01", "2025-12-31", "2026-02-02", "2026-02-03"]
VALUES = [110.0, 99.0, 104.5, 121.0, 108.9, 133.1]


def test_monthly_returns_are_measured_from_the_value_before_the_month() -> None:
    found = data.monthly_returns(DAYS, 100.0, VALUES)
    months_2025, year_2025 = found[2025]
    months_2026, year_2026 = found[2026]
    assert months_2025[10] == pytest.approx(-0.01)  # November: 99 from the start of 100
    assert months_2025[11] == pytest.approx(121 / 99 - 1)
    assert months_2025[:10] == [None] * 10
    assert year_2025 == pytest.approx(0.21)
    assert months_2026[0] is None  # no January
    assert months_2026[1] == pytest.approx(0.1)  # 133.1 from 121
    assert year_2026 == pytest.approx(0.1)


def test_drawdowns_count_the_start_as_a_high() -> None:
    assert data.drawdowns(100.0, [90.0, 100.0, 120.0, 60.0]) == pytest.approx([-0.1, 0.0, 0.0, -0.5])


def test_longest_drawdown_takes_the_longest_stretch_not_the_deepest() -> None:
    days = [f"2026-01-{day:02d}" for day in range(1, 9)]
    #        under, under, new high, deep, high, under, under, under
    values = [99.0, 98.0, 110.0, 50.0, 111.0, 110.0, 109.0, 110.5]
    assert data.longest_drawdown(days, 100.0, values) == (3, "2026-01-06", "2026-01-08")


def test_longest_drawdown_without_any_fall_is_none() -> None:
    assert data.longest_drawdown(["2026-01-01"], 100.0, [100.0]) is None
    assert data.longest_drawdown([], 100.0, []) is None


def test_trade_result_is_price_and_currency_less_commission() -> None:
    row = {"price_pnl_usd": 10.0, "currency_pnl_usd": -2.0, "commission_usd": 1.5}
    assert data.trade_result(row, "USD") == pytest.approx(6.5)
    assert data.trade_result(row, "GBP") is None


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), "3", True])
def test_what_is_not_a_number_is_none(value: object) -> None:
    assert data.number(value) is None


def test_missing_database_and_missing_tables_hold_nothing(tmp_path: Path) -> None:
    database = tmp_path / "registry.sqlite"
    store = data.BacktestStore(database)
    assert store.runs() == []
    assert store.run("0123456789ab") is None
    assert not database.exists(), "reading must not create the database"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE other (x)")
    assert store.runs() == []
    assert store.signals("0123456789ab", "", 1, 10) == ([], 0)
    assert store.outcomes("0123456789ab") == []


@pytest.mark.parametrize("run_id", ["", "new", "0123456789AB", "0123456789abc", "' OR 1=1 --"])
def test_a_run_id_that_cannot_exist_reads_nothing(tmp_path: Path, run_id: str) -> None:
    assert data.BacktestStore(tmp_path / "none.sqlite").run(run_id) is None


def test_a_damaged_database_raises(tmp_path: Path) -> None:
    database = tmp_path / "registry.sqlite"
    database.write_bytes(b"this is not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        data.BacktestStore(database).runs()
