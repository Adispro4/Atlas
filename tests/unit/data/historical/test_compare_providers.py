"""How two providers' stored prices differ (R90)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pandas as pd
import pytest

from src.data.historical.compare_providers import compare
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import provider_root


if TYPE_CHECKING:
    from pathlib import Path


def store(root: Path, provider: str, closes: list[float], start: str = "2024-01-01") -> None:
    index = pd.bdate_range(start, periods=len(closes), tz="UTC", name="timestamp")
    bars = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close"), closes), index=index, dtype="float64")
    bars["volume"] = 1.0
    ParquetStore(provider_root(root, provider)).write(bars, "SPY", "STK", "1 day")


def test_differences_over_the_shared_days(tmp_path: Path) -> None:
    store(tmp_path, "ibkr", [100.0, 100.0, 100.0, 100.0])
    store(tmp_path, "yahoo", [100.0, 101.0, 98.0, 100.0], start="2024-01-02")

    result = compare(tmp_path, "SPY", "ibkr", "yahoo")

    assert result.only_first == ["2024-01-01"]
    assert result.only_second == ["2024-01-05"]
    assert result.shared == 3
    assert result.median_difference == pytest.approx(0.01)
    assert result.largest_difference == pytest.approx(0.02)
    assert [row["day"] for row in result.largest_days] == ["2024-01-04", "2024-01-03", "2024-01-02"]
    assert result.largest_days[0]["difference"] == pytest.approx(-0.02)
    assert result.factor is None


def test_a_missed_split_shows_as_a_constant_factor(tmp_path: Path) -> None:
    store(tmp_path, "ibkr", [50.0] * 30)
    store(tmp_path, "databento", [50.0] * 2 + [500.0] * 25 + [50.0] * 3)

    result = compare(tmp_path, "SPY", "ibkr", "databento")

    assert result.factor == pytest.approx(10.0)
    assert (result.factor_from, result.factor_to) == ("2024-01-03", "2024-02-06")
    assert len(result.largest_days) == 20


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [("ibkr", "stooq", "no prices of provider"), ("ibkr", "ibkr", "two different"), ("yahoo", "ibkr", "no 1 day bars")],
)
def test_what_cannot_be_compared(tmp_path: Path, first: str, second: str, message: str) -> None:
    store(tmp_path, "ibkr", [1.0])
    (provider_root(tmp_path, "yahoo")).mkdir(parents=True)

    with pytest.raises(ValueError, match=message):
        compare(tmp_path, "SPY", first, second)
