"""Read-only reading of the saved backtests, and the figures that the pages work out from them.

Everything comes from the ``backtest_*`` tables of the research database (section 5b
of ``docs/specs/strategy-backtest/spec.md``). Nothing is converted between currencies:
each view currency has rows and columns of its own.
"""

from __future__ import annotations

import json
import math
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from src.core.releases import open_read_only


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    import pandas as pd


__all__: list[str] = [
    "RUN_ID",
    "BacktestStore",
    "Excursion",
    "Run",
    "drawdowns",
    "excursion",
    "longest_drawdown",
    "monthly_returns",
    "number",
    "trade_result",
]

RUN_ID = re.compile(r"[0-9a-f]{12}")


def number(value: object) -> float | None:
    """*value* as a number that can be shown, or ``None``."""
    if value is None or isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _object(text: object) -> dict[str, Any]:
    """The JSON object in *text*, empty for ``None``. Raises ``ValueError`` for anything else."""
    if text is None:
        return {}
    value = json.loads(str(text))
    if not isinstance(value, dict):
        msg = "a stored value is not a JSON object"
        raise ValueError(msg)
    return value


@dataclass(frozen=True)
class Run:
    """A row of ``backtest_runs``, with its JSON read."""

    run_id: str
    label: str | None
    status: str
    """As stored. ``store.backtest_run_status`` says what is true."""
    error: str | None
    notices: tuple[str, ...]
    created_at: str
    finished_at: str | None
    progress_day: str | None
    first_day: str | None
    last_day: str | None
    code_version: str | None
    request: Mapping[str, Any]
    settings: Mapping[str, Any]
    initial_equity: float | None
    """In GBP."""
    metrics: Mapping[str, Any]
    """Of the portfolio, by view currency."""
    release_id: str | None

    @property
    def entries(self) -> list[Mapping[str, Any]]:
        """The strategies as they were asked for."""
        return [entry for entry in self.request.get("strategies", []) if isinstance(entry, dict)]

    @property
    def names(self) -> list[str]:
        return [str(entry.get("name", "")) for entry in self.entries]

    @property
    def title(self) -> str:
        return self.label or ", ".join(self.names) or self.run_id

    @property
    def created_by(self) -> str:
        """Old runs do not say, and were started by the operator."""
        return str(self.request.get("created_by") or "operator")

    @property
    def batch(self) -> str | None:
        value = self.request.get("batch")
        return None if value is None else str(value)


def _run(row: Mapping[str, Any]) -> Run:
    notices = json.loads(row["notices"]) if row.get("notices") else []
    return Run(
        run_id=str(row["run_id"]),
        label=row.get("label"),
        status=str(row["status"]),
        error=row.get("error"),
        notices=tuple(str(text) for text in notices),
        created_at=str(row["created_at"]),
        finished_at=row.get("finished_at"),
        progress_day=row.get("progress_day"),
        first_day=row.get("first_day"),
        last_day=row.get("last_day"),
        code_version=row.get("code_version"),
        request=_object(row.get("request")),
        settings=_object(row.get("settings")),
        initial_equity=number(row.get("initial_equity")),
        metrics=_object(row.get("metrics")),
        release_id=row.get("release_id"),
    )


class BacktestStore:
    """The saved runs. Reading creates nothing: a missing database or table holds no rows.

    Every method can raise ``sqlite3.Error``, and ``ValueError`` for a value that cannot be read.
    """

    def __init__(self, database: Path) -> None:
        self.database = database

    def runs(self) -> list[Run]:
        """Every backtest, newest first. Replays of releases are left out."""
        found = self._rows("backtest_runs", "ORDER BY created_at DESC, run_id")
        return [_run(row) for row in found if row.get("release_id") is None]

    def run(self, run_id: str) -> Run | None:
        if not RUN_ID.fullmatch(run_id):
            return None
        found = self._rows("backtest_runs", "WHERE run_id = ?", run_id)
        return _run(found[0]) if found else None

    def strategies(self, run_id: str) -> list[dict[str, Any]]:
        """In the order of the request, with ``parameters``, symbols and ``metrics`` read."""
        rows = self._rows("backtest_strategies", "WHERE run_id = ? ORDER BY position", run_id)
        for row in rows:
            row["parameters"] = _object(row["parameters"])
            row["metrics"] = _object(row["metrics"])
            row["symbols"] = [str(symbol) for symbol in json.loads(row["symbols"])]
            row["extra_symbols"] = [str(symbol) for symbol in json.loads(row["extra_symbols"])]
        return rows

    def symbols(self, run_id: str) -> list[dict[str, Any]]:
        return self._rows("backtest_symbols", "WHERE run_id = ? ORDER BY symbol", run_id)

    def equity(self, run_id: str, currency: str) -> dict[str, list[dict[str, Any]]]:
        """The daily rows in *currency* by strategy, oldest first. The portfolio is ``""``."""
        rows = self._rows("backtest_equity", "WHERE run_id = ? AND currency = ? ORDER BY day", run_id, currency)
        found: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            found.setdefault(str(row["strategy"]), []).append(row)
        return found

    def trades(self, run_id: str) -> list[dict[str, Any]]:
        return self._rows("backtest_trades", "WHERE run_id = ? ORDER BY number", run_id)

    def signals(self, run_id: str, outcome: str, page: int, per_page: int) -> tuple[list[dict[str, Any]], int]:
        """One page of the signals, oldest first, each with its ``orders``, and how many there are."""
        where, values = "WHERE run_id = ?", [run_id]
        if outcome:
            where, values = f"{where} AND outcome = ?", [*values, outcome]
        total = self._value("backtest_signals", f"SELECT COUNT(*) FROM backtest_signals {where}", *values) or 0  # noqa: S608
        rows = self._rows(
            "backtest_signals", f"{where} ORDER BY number LIMIT ? OFFSET ?", *values, per_page, (page - 1) * per_page
        )
        numbers = [row["number"] for row in rows]
        orders = (
            self._rows(
                "backtest_orders",
                f"WHERE run_id = ? AND signal_number IN ({', '.join('?' * len(numbers))}) ORDER BY signal_number, number",
                run_id,
                *numbers,
            )
            if numbers
            else []
        )
        for row in rows:
            row["orders"] = [order for order in orders if order["signal_number"] == row["number"]]
        return rows, total

    def outcomes(self, run_id: str) -> list[str]:
        if not self._rows("backtest_signals", "LIMIT 1"):
            return []
        with closing(open_read_only(self.database)) as connection:
            found = connection.execute(
                "SELECT DISTINCT outcome FROM backtest_signals WHERE run_id = ? ORDER BY outcome", (run_id,)
            ).fetchall()
        return [str(row[0]) for row in found]

    def _value(self, table: str, sql: str, *values: object) -> Any:
        if not self.database.exists():
            return None
        with closing(open_read_only(self.database)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone() is None:
                return None
            row = connection.execute(sql, values).fetchone()
            return None if row is None else row[0]

    def _rows(self, table: str, tail: str, *values: object) -> list[dict[str, Any]]:
        if not self.database.exists():
            return []
        with closing(open_read_only(self.database)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone() is None:
                return []
            cursor = connection.execute(f"SELECT * FROM {table} {tail}", values)  # noqa: S608
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


# ── Figures ──────────────────────────────────────────────────────────────


def drawdowns(start: float, values: Sequence[float]) -> list[float]:
    """For each day, how far below the highest value so far, as a share of it: 0 or less.

    *start* is what there was before the first day, and counts as a high.
    """
    peak, found = start, []
    for value in values:
        peak = max(peak, value)
        found.append(value / peak - 1 if peak > 0 else 0.0)
    return found


def longest_drawdown(days: Sequence[str], start: float, values: Sequence[float]) -> tuple[int, str, str] | None:
    """The longest stretch below an earlier high: its trading days, and its first and last day."""
    best: tuple[int, str, str] | None = None
    first = 0
    length = 0
    for index, fall in enumerate(drawdowns(start, values)):
        if fall >= 0:
            length = 0
            continue
        if not length:
            first = index
        length += 1
        if best is None or length > best[0]:
            best = length, days[first], days[index]
    return best


def monthly_returns(
    days: Sequence[str], start: float, values: Sequence[float]
) -> dict[int, tuple[list[float | None], float | None]]:
    """By year, the return of each of the 12 months and of the year. ``None`` for a month without days.

    A month is measured from the last value before it, the first one from *start*.
    A year is measured the same way.
    """
    ends: dict[tuple[int, int], float] = {}
    for day, value in zip(days, values, strict=True):
        when = date.fromisoformat(day)
        ends[when.year, when.month] = value
    result: dict[int, tuple[list[float | None], float | None]] = {}
    before = start
    months: dict[int, list[float | None]] = {}
    year_start: dict[int, float] = {}
    year_end: dict[int, float] = {}
    for (year, month), end in sorted(ends.items()):
        months.setdefault(year, [None] * 12)[month - 1] = end / before - 1 if before > 0 else None
        year_start.setdefault(year, before)
        year_end[year] = end
        before = end
    for year, found in months.items():
        opening = year_start[year]
        result[year] = found, year_end[year] / opening - 1 if opening > 0 else None
    return result


@dataclass(frozen=True)
class Excursion:
    """How far a trade went for and against the position, as shares of the entry price. Both are 0 or more."""

    best: float
    worst: float


def excursion(trade: Mapping[str, Any], bars: pd.DataFrame) -> Excursion | None:
    """The furthest points of *trade* in the daily bars from its entry day to its exit day, both in full.

    ``None`` if there is no bar of those days, or no usable entry price.
    """
    entry = number(trade["entry_price"])
    if entry is None or entry <= 0 or bars.empty:
        return None
    first, last = date.fromisoformat(trade["entry_day"]), date.fromisoformat(trade["exit_day"])
    held = bars[[first <= _day(stamp) <= last for stamp in bars.index]]
    if held.empty:
        return None
    high, low = float(held["high"].max()), float(held["low"].min())
    if not (math.isfinite(high) and math.isfinite(low)):
        return None
    up, down = high / entry - 1, 1 - low / entry
    best, worst = (down, up) if trade["side"] == "short" else (up, down)
    return Excursion(max(best, 0.0), max(worst, 0.0))


def _day(stamp: datetime) -> date:
    return stamp.date()


def trade_result(trade: Mapping[str, Any], currency: str) -> float | None:
    """What a trade made after commission, in the view *currency*."""
    suffix = currency.lower()
    parts = [number(trade.get(f"{name}_{suffix}")) for name in ("price_pnl", "currency_pnl", "commission")]
    if any(part is None for part in parts):
        return None
    price, rate, commission = (part or 0.0 for part in parts)
    return price + rate - commission
