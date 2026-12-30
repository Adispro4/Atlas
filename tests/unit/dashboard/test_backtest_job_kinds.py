"""The sentences of the kinds of job that the Backtests pages queue."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from src.dashboard.jobs import DOWNLOAD_PRICES, DOWNLOAD_RATES, JOB_KINDS, STRATEGY_BACKTEST


if TYPE_CHECKING:
    from pathlib import Path


def test_the_new_kinds_are_registered() -> None:
    assert {"strategy_backtest", "download_prices", "download_rates"} <= JOB_KINDS.keys()


def test_a_download_names_its_symbols_and_first_day() -> None:
    arguments = ["--config=c.yaml", "download", "--symbols=KO,PEP", "--start=20200105"]
    assert DOWNLOAD_PRICES.describe(arguments) == (
        "Download daily prices of KO, PEP from IBKR, from 5 January 2020 to today."
    )


def test_a_download_of_rates_names_its_first_day() -> None:
    assert DOWNLOAD_RATES.describe(["rates", "--start=20100101"]) == (
        "Download daily exchange rates between pounds and dollars from IBKR, from 1 January 2010 to today."
    )


def test_a_backtest_is_told_from_its_request(tmp_path: Path) -> None:
    file = tmp_path / "input.txt"
    file.write_text(json.dumps({"strategies": [{"name": "a"}], "start": "2020-01-02", "end": None}))
    assert STRATEGY_BACKTEST.describe(["strategy-backtest", "--request", str(file), "--json"]) == (
        "Test a on stored daily prices, from 2 January 2020 to the newest stored day."
    )


@pytest.mark.parametrize("content", [None, "not json", "[]", "{}", '{"strategies": [1], "start": "x"}'])
def test_a_backtest_whose_request_is_gone_or_damaged_still_has_a_sentence(tmp_path: Path, content: str | None) -> None:
    file = tmp_path / "input.txt"
    if content is not None:
        file.write_text(content)
    assert STRATEGY_BACKTEST.describe(["strategy-backtest", "--request", str(file)]) == (
        "Test strategies on stored daily prices."
    )
    assert STRATEGY_BACKTEST.describe(["strategy-backtest"]) == "Test strategies on stored daily prices."
