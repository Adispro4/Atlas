"""What the drift check stored, and the dated days of the backtests behind releases (R51, R101, R102).

Read-only, from ``drift_sessions``, ``drift_prompts``, ``size_changes``,
``drift_orders`` and ``strategy_trades`` in the state database of an account, and
from the research steps and runs in the database of its releases. A file or table
that is not there gives nothing. Readers raise ``UNREADABLE``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING

from src.core.backtest_results import BacktestStore
from src.core.currency import VIEW_CURRENCIES
from src.core.research_store import ResearchStore
from src.dashboard.activity import UNREADABLE
from src.dashboard.store import table_columns, table_rows


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from src.core.releases import Release
    from src.dashboard.settings import Account


__all__: list[str] = [
    "DriftRow",
    "Prompt",
    "SizeChange",
    "drift_names",
    "read_closing_fills",
    "read_costs",
    "read_drift_rows",
    "read_prompts",
    "read_size_changes",
    "unseen_days_by_date",
]

_SAME = 1e-9
"""Returns that are worked out again from the stored figures differ by no more than this."""


@dataclass(frozen=True)
class DriftRow:
    """One check of ``drift_sessions``."""

    day: date
    begins: bool
    daily_return: float | None
    """``None`` for a row that only starts the measuring."""
    fall: float
    """A positive number: 0.1 is 10% below the highest point."""
    look_limit: float | None
    act_limit: float | None
    level: int
    could_open: bool


@dataclass(frozen=True)
class Prompt:
    """One row of ``drift_prompts``."""

    strategy_name: str
    release_id: str
    raised_at: datetime
    day: date
    level: int
    reason: str
    done: str | None
    answered_at: datetime | None
    answer: str | None
    note: str | None


@dataclass(frozen=True)
class SizeChange:
    at: datetime
    factor: float
    reason: str


def read_drift_rows(account: Account, name: str, release_id: str) -> list[DriftRow]:
    """The checks of one release, oldest first. Raises ``UNREADABLE``."""
    found = table_rows(
        account.state_db,
        "drift_sessions",
        "SELECT session_date, begins, daily_return, fall, look_limit, act_limit, level, could_open "
        "FROM drift_sessions WHERE strategy_name = ? AND release_id = ? ORDER BY id",
        (name, release_id),
    )
    return [
        DriftRow(
            date.fromisoformat(str(day)),
            bool(begins),
            None if value is None else _finite(value),
            _finite(fall),
            None if look is None else _finite(look),
            None if act is None else _finite(act),
            int(str(level)),
            bool(could_open),
        )
        for day, begins, value, fall, look, act, level, could_open in found
    ]


def read_prompts(account: Account, name: str) -> list[Prompt]:
    """Every prompt of the strategy, the newest first. Raises ``UNREADABLE``."""
    found = table_rows(
        account.state_db,
        "drift_prompts",
        "SELECT strategy_name, release_id, raised_at, session_date, level, reason, done, answered_at, answer, note "
        "FROM drift_prompts WHERE strategy_name = ? ORDER BY id DESC",
        (name,),
    )
    return [
        Prompt(
            str(strategy),
            str(release),
            _moment(raised),
            date.fromisoformat(str(day)),
            int(str(level)),
            str(reason),
            None if done is None else str(done),
            None if answered is None else _moment(answered),
            None if answer is None else str(answer),
            None if note is None else str(note),
        )
        for strategy, release, raised, day, level, reason, done, answered, answer, note in found
    ]


def read_size_changes(account: Account, name: str) -> list[SizeChange]:
    """Each beginning and end of half size, the newest first. Raises ``UNREADABLE``."""
    found = table_rows(
        account.state_db,
        "size_changes",
        "SELECT changed_at, factor, reason FROM size_changes WHERE strategy_name = ? ORDER BY id DESC",
        (name,),
    )
    return [SizeChange(_moment(at), _finite(factor), str(reason)) for at, factor, reason in found]


def read_costs(account: Account, name: str, release_id: str) -> list[tuple[date, float]]:
    """Day and cost in hundredths of a percent of each order that the check compared. Raises ``UNREADABLE``."""
    found = table_rows(
        account.state_db,
        "drift_orders",
        "SELECT session_date, cost_bps FROM drift_orders WHERE strategy_name = ? AND release_id = ? "
        "ORDER BY session_date, perm_id",
        (name, release_id),
    )
    return [(date.fromisoformat(str(day)), _finite(cost)) for day, cost in found]


def read_closing_fills(account: Account, name: str, release_id: str) -> list[tuple[str, datetime]]:
    """Symbol and time of each fill of the release that closed or reduced a position. Raises ``UNREADABLE``."""
    columns = table_columns(account.state_db, "strategy_trades")
    if not {"release_id", "exit_reason"} <= columns:
        return []
    found = table_rows(
        account.state_db,
        "strategy_trades",
        "SELECT symbol, trade_time FROM strategy_trades WHERE strategy_name = ? AND release_id = ? "
        "AND exit_reason IS NOT NULL ORDER BY id",
        (name, release_id),
    )
    return [(str(symbol), _moment(at)) for symbol, at in found]


def drift_names(account: Account) -> set[str]:
    """Every strategy that the drift check has a row about. An unreadable table adds nothing."""
    names: set[str] = set()
    for table in ("drift_sessions", "drift_prompts", "size_changes"):
        try:
            rows = table_rows(account.state_db, table, f"SELECT DISTINCT strategy_name FROM {table}")  # noqa: S608 - fixed names
        except UNREADABLE:  # said by the part of the page that reads this table
            continue
        names.update(str(row[0]) for row in rows)
    return names


def unseen_days_by_date(database: Path, release: Release) -> Mapping[date, float] | None:
    """The unseen days behind *release* with their dates, or ``None`` if they cannot be found.

    A release keeps the returns without their days. They are those of a finished
    check of the same form: the test windows of its walk-forward, then the days of
    its run from ``unseen_from`` on. Only a check whose figures are exactly those
    of the release counts. Raises ``sqlite3.Error``, ``OSError`` or ``ValueError``.
    """
    if release.expected is None:
        return None
    wanted = release.expected.returns
    research = ResearchStore(database)
    runs = BacktestStore(database)
    for check in research.steps(release.form.strategy):
        if (check.step, check.status, check.fingerprint) != ("check", "finished", release.form.fingerprint):
            continue
        if check.source_step is None or check.run_id is None or check.result is None:
            continue
        unseen_from = date.fromisoformat(check.result["unseen_from"])
        run = runs.run(check.run_id)
        if run is None or run.initial_equity is None:
            continue
        tested = [(day.day, day.daily_return) for day in research.days(check.source_step)]
        for currency in VIEW_CURRENCIES:
            before = run.initial_equity
            kept: list[tuple[date, float]] = []
            for row in runs.equity(check.run_id, currency).get(release.form.strategy, []):
                day, equity = date.fromisoformat(str(row["day"])), float(row["equity"])
                if day >= unseen_from and before > 0:
                    kept.append((day, equity / before - 1))
                before = equity
            found = [*tested, *kept]
            if len(found) == len(wanted) and all(
                math.isclose(value, other, abs_tol=_SAME) for (_, value), other in zip(found, wanted, strict=True)
            ):
                return dict(found)
    return None


def _finite(value: object) -> float:
    number = float(str(value))
    if not math.isfinite(number):
        msg = f"a stored value is not a number: {value}"
        raise ValueError(msg)
    return number


def _moment(value: object) -> datetime:
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        msg = f"time without a time zone: {value}"
        raise ValueError(msg)
    return moment
