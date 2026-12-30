"""``research.py signal-differences`` with a saved strategy and the prices of two providers."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import provider_root
from tests.e2e.test_define_command import research  # noqa: F401 - a fixture
from tests.e2e.test_strategy_backtest_command import _isolated, folder  # noqa: F401 - fixtures
from tests.unit.strategy.built import CLOSE, above, number, side, single


if TYPE_CHECKING:
    from tests.e2e.test_define_command import Research
    from tests.unit.backtest.test_strategy_runs import Folder


DRAFT = {"definition": single("cross", long=side(above(CLOSE, number(105)))), "symbol": "AAA"}


def second_provider(folder: Folder, change: dict[date, float]) -> pd.DataFrame:  # noqa: F811
    """The prices of AAA from another provider, with other closes on the days of *change*."""
    bars = folder.store.read("AAA", "STK", "1 day")
    assert bars is not None
    bars = bars.copy()
    for day, close in change.items():
        stamp = pd.Timestamp(day, tz="UTC")
        bars.loc[stamp, ["open", "high", "low", "close"]] = close
    root = provider_root(folder.root / "historical", "yahoo")
    ParquetStore(root).write(bars, "AAA", "STK", "1 day")
    return bars


def test_the_days_of_a_saved_strategy_that_differ(research: Research, folder: Folder) -> None:  # noqa: F811
    assert research("define", "save", "-", given=DRAFT)[0] == 0
    day = date(2026, 2, 9)
    stored = folder.store.read("AAA", "STK", "1 day")
    assert stored is not None
    was = float(stored.loc[pd.Timestamp(day, tz="UTC"), "close"])
    new = 110.0 if was <= 105 else 100.0
    second_provider(folder, {day: new})

    code, [answer] = research("signal-differences", "cross", "--providers", "ibkr,yahoo")

    assert code == 0, answer
    assert (answer["ok"], answer["name"], answer["version"]) == (True, "cross", 1)
    assert answer["providers"] == ["ibkr", "yahoo"]
    assert answer["differing_days"] == 1
    [rule] = answer["rules"]
    [row] = rule["only_second"] if new > 105 else rule["only_first"]
    assert row == {"day": day.isoformat(), "first_close": was, "second_close": new}


def test_what_cannot_be_compared_is_said_with_its_field(research: Research, folder: Folder) -> None:  # noqa: F811
    assert research("define", "save", "-", given=DRAFT)[0] == 0
    second_provider(folder, {})

    def refused(*arguments: str) -> dict[str, Any]:
        code, [answer] = research("signal-differences", *arguments)
        assert code == 1
        assert answer["ok"] is False
        return dict(answer["problems"][0])

    assert refused("cross", "--providers", "ibkr")["field"] == "providers"
    assert refused("cross", "--providers", "ibkr,ibkr")["field"] == "providers"
    assert "no prices of nobody" in refused("cross", "--providers", "ibkr,nobody")["text"]
    assert refused("gone", "--providers", "ibkr,yahoo") == {"field": "name", "text": "There is no strategy gone."}
    assert refused("cross", "--version", "7", "--providers", "ibkr,yahoo") == {
        "field": "version",
        "text": "There is no version 7 of cross.",
    }


def test_a_symbol_that_a_provider_lacks_is_said(research: Research, folder: Folder) -> None:  # noqa: F811
    assert research("define", "save", "-", given={**DRAFT, "symbol": "BBB"})[0] == 0
    second_provider(folder, {})

    code, [answer] = research("signal-differences", "cross", "--providers", "ibkr,yahoo")

    assert code == 1
    assert answer["problems"] == [{"field": "symbol", "text": "There are no stored daily prices of BBB from yahoo."}]
