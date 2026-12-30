"""How the stored prices of two providers differ over the days that both have (R90)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.data.historical.import_checks import DAILY_BAR_SIZES
from src.data.historical.import_preview import bar_time
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import list_providers, provider_root


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["Comparison", "compare"]

_LARGEST = 20
_TOLERANCE = 0.01
_LEAST_DAYS = 3


@dataclass(frozen=True)
class Comparison:
    """Differences are of *second* relative to *first*, so 0.01 means 1% higher. JSON-serialisable."""

    symbol: str
    first: str
    second: str
    bar_size: str
    only_first: list[str] = field(default_factory=list)
    only_second: list[str] = field(default_factory=list)
    shared: int = 0
    median_difference: float | None = None
    largest_difference: float | None = None
    largest_days: list[dict[str, Any]] = field(default_factory=list)
    factor: float | None = None
    """*second* is about this many times *first* from ``factor_from`` to ``factor_to``."""
    factor_from: str | None = None
    factor_to: str | None = None


def compare(
    storage_root: Path, symbol: str, first: str, second: str, bar_size: str = "1 day", sec_type: str = "STK"
) -> Comparison:
    """Compare the closes of two providers. Raises ``ValueError`` if one has no bars of the symbol."""
    if first == second:
        msg = f"give two different providers, not {first} twice"
        raise ValueError(msg)
    closes = [_closes(storage_root, provider, symbol, sec_type, bar_size) for provider in (first, second)]
    one, two = closes
    daily = bar_size in DAILY_BAR_SIZES
    shared = one.index.intersection(two.index)
    result: dict[str, Any] = {
        "only_first": [bar_time(stamp, daily) for stamp in one.index.difference(two.index)],
        "only_second": [bar_time(stamp, daily) for stamp in two.index.difference(one.index)],
        "shared": len(shared),
    }
    if len(shared):
        difference = two.loc[shared] / one.loc[shared] - 1
        size = difference.abs()
        result["median_difference"] = float(size.median())
        result["largest_difference"] = float(size.max())
        result["largest_days"] = [
            {
                "day": bar_time(stamp, daily),
                "first": float(one.loc[stamp]),
                "second": float(two.loc[stamp]),
                "difference": float(difference.loc[stamp]),
            }
            for stamp in size.sort_values(ascending=False, kind="stable").index[:_LARGEST]
        ]
        ratios = two.loc[shared] / one.loc[shared]
        if run := _longest_run(ratios):
            start, end = run
            result["factor"] = float(ratios.iloc[start:end].median())
            result["factor_from"] = bar_time(shared[start], daily)
            result["factor_to"] = bar_time(shared[end - 1], daily)
    return Comparison(symbol, first, second, bar_size, **result)


def _closes(storage_root: Path, provider: str, symbol: str, sec_type: str, bar_size: str) -> pd.Series:
    if provider not in list_providers(storage_root):
        msg = f"there are no prices of provider {provider!r}. There are: {', '.join(list_providers(storage_root))}"
        raise ValueError(msg)
    bars = ParquetStore(provider_root(storage_root, provider)).read(symbol, sec_type, bar_size)
    if bars is not None and "synthetic" in bars.columns:
        bars = bars[~bars["synthetic"].eq(True)]
    if bars is None or bars.empty:
        msg = f"{provider} has no {bar_size} bars of {symbol} stored"
        raise ValueError(msg)
    closes = bars["close"].astype("float64")
    if bar_size in DAILY_BAR_SIZES:
        closes.index = pd.DatetimeIndex(closes.index).normalize()
    return closes


def _longest_run(ratios: pd.Series) -> tuple[int, int] | None:
    """The longest stretch of shared bars that differ by one and the same factor, as positions."""
    values = ratios.to_numpy()
    best: tuple[int, int] | None = None
    start = 0
    for end in range(1, len(values) + 1):
        if end < len(values) and abs(values[end] / values[start] - 1) <= _TOLERANCE:
            continue
        differs = abs(values[start] - 1) > _TOLERANCE
        if differs and end - start >= _LEAST_DAYS and (best is None or end - start > best[1] - best[0]):
            best = (start, end)
        start = end
    return best
