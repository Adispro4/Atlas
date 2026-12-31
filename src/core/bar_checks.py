"""Checks on daily bars before a strategy sees them, shared by live trading and the strategy backtest.

A wrong price looks like a signal. A split that is not in the older bars, for
example, looks like a crash. So a strategy skips the day if a bar that is new
to it is missing, impossible, or far from the bar before. Its position stays,
with its stop-loss and target.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import numpy as np


if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Sequence
    from datetime import date

    import pandas as pd

    from src.core.config import DataConfig


__all__: list[str] = [
    "AcceptedJumps",
    "BarChecker",
    "BarFinding",
    "bars_hash",
    "describe",
    "scale_change",
    "usable_bars",
    "with_older_bars",
]

type AcceptedJumps = Collection[tuple[str, date]]
"""Symbol and day of the jumps that Adam has marked as real."""

_PRICES = ["open", "high", "low", "close"]
_COLUMNS = [*_PRICES, "volume"]

_ROUNDING = 0.001
"""Prices adjusted for a split are rounded, so a close may lie this share outside high and low."""

_LEAST_COMMON_DAYS = 3
_SCALE_TOLERANCE = 0.01


@dataclass(frozen=True)
class BarFinding:
    """Something wrong, or at least unusual, in the bars of one symbol."""

    symbol: str
    day: date
    kind: Literal["missing", "impossible", "jump", "split"]
    text: str


class BarChecker:
    """Looks for days on which the bars of a symbol cannot be trusted.

    *accepted_jumps* is asked only when a jump was found, so it may read a file.
    """

    def __init__(self, config: DataConfig, accepted_jumps: Callable[[], AcceptedJumps]) -> None:
        self._limit_pct = config.max_daily_move_pct
        self._limits_pct = config.max_daily_move_pct_by_symbol
        self._accepted_jumps = accepted_jumps

    def findings(self, symbol: str, bars: pd.DataFrame, sessions: Iterable[date]) -> list[BarFinding]:
        """What is wrong with the bars of *sessions*, oldest first, and at most one finding for each.

        *bars* are all daily bars as they were received or stored. Sessions
        before the first bar are left out, because the symbol did not trade
        yet. After the last bar only one session is reported.
        """
        limit_pct = self._limits_pct.get(symbol, self._limit_pct)
        received = {stamp.date() for stamp in bars.index[_is_real(bars)]}
        usable = usable_bars(bars)
        before = usable["close"].shift(1)
        up_pct = (usable["high"] / before - 1) * 100
        down_pct = (usable["low"] / before - 1) * 100
        moves = {stamp.date(): (up, down) for stamp, up, down in zip(usable.index, up_pct, down_pct, strict=True)}
        findings: list[BarFinding] = []
        for day in sorted(sessions):
            if not received or day < min(received):
                continue
            if day not in moves:
                if day in received:
                    text = f"the bar of {symbol} on {day} is impossible, such as a high below the low"
                    findings.append(BarFinding(symbol, day, "impossible", text))
                    continue
                findings.append(BarFinding(symbol, day, "missing", f"{symbol} has no bar of {day}"))
                if day > max(received):
                    break
                continue
            move = max(moves[day], key=abs)
            if abs(move) > limit_pct and (symbol, day) not in self._accepted_jumps():
                text = f"{symbol} moved by {move:+.0f}% on {day}, and more than {limit_pct:g}% may be wrong data"
                findings.append(BarFinding(symbol, day, "jump", text))
        return findings


def describe(findings: Sequence[BarFinding]) -> str:
    """The reason why a strategy skips the day, for logs, alerts and results."""
    return "daily bars to check: " + "; ".join(finding.text for finding in findings)


def usable_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """The bars that a strategy may see, oldest first.

    Placeholders for missing bars are left out, and so are bars with numbers
    that no session can have.
    """
    real = bars.loc[_is_real(bars), _COLUMNS].astype("float64")
    highest = real[_PRICES].max(axis=1)
    lowest = real[_PRICES].min(axis=1)
    possible = (
        np.isfinite(real).all(axis=1)
        & (lowest > 0)
        & (real["volume"] >= 0)
        & (highest <= real["high"] * (1 + _ROUNDING))
        & (lowest >= real["low"] * (1 - _ROUNDING))
    )
    return real[possible].sort_index().assign(synthetic=False)


def scale_change(stored: pd.DataFrame, received: pd.DataFrame) -> float | None:
    """By what factor *received* prices differ from the *stored* ones of the same days.

    IBKR adjusts all earlier bars after a split, so the factor is the same on
    every day. Returns ``None`` if the prices agree, or differ on some days only.
    """
    common = stored.index.intersection(received.index)
    if len(common) < _LEAST_COMMON_DAYS:
        return None
    ratios = received.loc[common, "close"].astype("float64") / stored.loc[common, "close"].astype("float64")
    factor = float(ratios.median())
    if not np.isfinite(factor) or factor <= 0 or abs(factor - 1) <= _SCALE_TOLERANCE:
        return None
    return factor if bool((abs(ratios / factor - 1) <= _SCALE_TOLERANCE).all()) else None


def with_older_bars(stored: pd.DataFrame, received: pd.DataFrame, factor: float) -> pd.DataFrame:
    """*received*, preceded by the *stored* bars that are older, on the new scale."""
    import pandas as pd

    older = stored[stored.index < received.index[0]]
    prices = ["open", "high", "low", "close"]
    older = older.assign(**{column: older[column] * factor for column in prices}, volume=older["volume"] / factor)
    synthetic = older["synthetic"].eq(True) if "synthetic" in older.columns else False
    return pd.concat([older.assign(synthetic=synthetic), received.assign(synthetic=False)])


def bars_hash(bars: pd.DataFrame) -> str:
    """The hash that tells whether stored bars are still those of a backtest.

    The column ``synthetic`` counts only if it marks a bar. A morning run of
    ``live.py`` adds it to a history without one, which changes no price.
    """
    if "synthetic" in bars.columns:
        marked = bars["synthetic"].eq(True)
        bars = bars.assign(synthetic=marked) if marked.any() else bars.drop(columns="synthetic")
    return hashlib.sha256(bars.to_csv(lineterminator="\n").encode()).hexdigest()


def _is_real(bars: pd.DataFrame) -> pd.Series[bool]:
    import pandas as pd

    if "synthetic" not in bars.columns:
        return pd.Series(True, index=bars.index)
    return ~bars["synthetic"].eq(True)  # bars that were added later may have no value here
