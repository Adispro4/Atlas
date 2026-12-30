"""What an import understood from a file, before anything is stored."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    import pandas as pd


__all__: list[str] = ["ImportPreview", "bar_rows", "bar_time"]

_SHOWN = 5


@dataclass(frozen=True)
class ImportPreview:
    """JSON-serialisable through ``dataclasses.asdict``. The import stops if *problems* is not empty."""

    provider: str | None
    symbol: str
    bar_size: str
    sec_type: str
    currency: str | None = None
    time_zone: str | None = None
    bars: int = 0
    first: str | None = None
    last: str | None = None
    first_bars: list[dict[str, Any]] = field(default_factory=list)
    last_bars: list[dict[str, Any]] = field(default_factory=list)
    columns: dict[str, str] = field(default_factory=dict)
    adjustments: list[str] = field(default_factory=list)
    duplicates_merged: int = 0
    rows_rejected: int = 0
    findings: list[str] = field(default_factory=list)
    overlap: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def bar_time(stamp: pd.Timestamp, daily: bool) -> str:
    return str(stamp.date().isoformat() if daily else stamp.isoformat())


def bar_rows(df: pd.DataFrame, daily: bool) -> dict[str, Any]:
    """The count, the period and the first and last bars, as fields of ``ImportPreview``."""
    if df.empty:
        return {"bars": 0}
    rows = [
        {"time": bar_time(stamp, daily), **{name: float(value) for name, value in bar.items()}}
        for stamp, bar in df[["open", "high", "low", "close", "volume"]].iterrows()
    ]
    return {
        "bars": len(rows),
        "first": rows[0]["time"],
        "last": rows[-1]["time"],
        "first_bars": rows[:_SHOWN],
        "last_bars": rows[-_SHOWN:],
    }
