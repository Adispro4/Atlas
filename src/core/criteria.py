"""The marks by which research judges a strategy, and a record of when they changed (R69).

They come from the configuration. A release keeps those of its promotion, and
nothing reads this record to decide anything.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.core.releases import open_read_only


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.config import SystemConfig


__all__: list[str] = ["LOW_WALK_EFFICIENCY", "Change", "CriteriaLog", "Criterion", "criteria_of"]

LOW_WALK_EFFICIENCY = 0.5
"""A walk-forward below this is warned about. It does not block promotion."""
_TIMEOUT_SECONDS = 5.0
_TABLE = """
CREATE TABLE IF NOT EXISTS research_criteria (
    id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, criteria TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class Criterion:
    """One mark, in words."""

    name: str
    text: str
    value: str


@dataclass(frozen=True)
class Change:
    """A mark that was different from the one recorded before."""

    at: str
    name: str
    text: str
    old: str | None
    """``None`` for a mark that was not there before."""
    new: str | None
    """``None`` for a mark that is no longer there."""


def criteria_of(config: SystemConfig) -> list[Criterion]:
    """Every mark that the path from idea to live uses."""
    settings = config.backtest
    stress = config.pipeline.stress_test_thresholds
    required = [
        f"{item.name} ({item.start} to {item.end})"
        for item in config.stress_test.scenarios
        if item.fail_action == "ABANDON"
    ]
    thresholds = settings.evaluator_thresholds
    return [
        Criterion("closed_trades", "Closed trades that a backtest needs", f"at least {settings.promotion_min_trades}"),
        Criterion(
            "neighbour_share",
            "Share of the best Sharpe ratio that neighbouring numbers of a search must reach",
            f"at least {settings.least_neighbour_share:.0%}",
        ),
        Criterion(
            "confidence",
            "Confidence score on unseen data for one tested version. More versions raise it",
            f"at least {settings.least_confidence:.2%}",
        ),
        Criterion("unseen_trades", "Closed trades on unseen days", f"at least {settings.least_unseen_trades}"),
        Criterion(
            "turnover",
            "Times a year a list of symbols may exchange its whole capital",
            f"at most {settings.most_yearly_turnover:g}",
        ),
        Criterion("kept_aside", "Share of the days that are kept aside", f"{settings.oos_split_ratio:.0%}"),
        Criterion("stress_periods", "Stress periods that must be survived", ", ".join(required) or "none"),
        Criterion(
            "stress_drawdown",
            "Largest fall allowed in a required stress period",
            f"at most {-stress.max_drawdown_floor:.0%}",
        ),
        Criterion(
            "stress_equity",
            "Capital that must remain in a required stress period",
            f"at least {stress.equity_survival_floor:.0%}",
        ),
        Criterion(
            "stress_trades",
            "Closed trades in a required stress period",
            f"at least {stress.min_trades_per_scenario}",
        ),
        Criterion(
            "walk_efficiency",
            "Walk-forward efficiency, below which there is a warning",
            f"at least {LOW_WALK_EFFICIENCY:.2f}",
        ),
        Criterion(
            "sharpe_drop",
            "Fall of the Sharpe ratio on unseen days against the first days, above which there is a warning",
            f"at most {thresholds.get('sharpe_degradation_limit', 0.35):.0%}",
        ),
        Criterion(
            "drawdown_ratio",
            "Largest fall on unseen days against the first days, above which there is a warning",
            f"at most {thresholds.get('max_drawdown_ratio_limit', 1.5):g} times",
        ),
        Criterion(
            "correlation",
            "Likeness to another strategy, from which there is a warning",
            f"below {config.correlation.thresholds.redundancy_floor:.2f}",
        ),
    ]


class CriteriaLog:
    """The marks as they were, in the research database. Reading creates nothing.

    Every method can raise ``sqlite3.Error``.
    """

    def __init__(self, database: Path) -> None:
        self._database = database

    def record(self, config: SystemConfig) -> None:
        """Save today's marks if they differ from the last ones saved."""
        today = json.dumps([asdict(item) for item in criteria_of(config)])
        self._database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS, isolation_level=None)) as connection:
            connection.execute(_TABLE)
            connection.execute("BEGIN IMMEDIATE")  # two commands must not both save the same change
            try:
                last = connection.execute("SELECT criteria FROM research_criteria ORDER BY id DESC LIMIT 1").fetchone()
                if last is None or last[0] != today:
                    connection.execute(
                        "INSERT INTO research_criteria (recorded_at, criteria) VALUES (?, ?)",
                        (datetime.now(UTC).isoformat(), today),
                    )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def changes(self) -> list[Change]:
        """What changed and when, the newest first. The first record changes nothing."""
        if not self._database.exists():
            return []
        with closing(open_read_only(self._database)) as connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'research_criteria'"
            ).fetchone():
                return []
            rows = connection.execute("SELECT recorded_at, criteria FROM research_criteria ORDER BY id").fetchall()
        found: list[Change] = []
        before: dict[str, Criterion] | None = None
        for at, text in rows:
            after = {item["name"]: Criterion(**item) for item in json.loads(text)}
            if before is not None:
                for name in {**before, **after}:
                    old, new = before.get(name), after.get(name)
                    values = (None if old is None else old.value, None if new is None else new.value)
                    if values[0] != values[1]:
                        shown = new or old
                        assert shown is not None
                        found.append(Change(at, name, shown.text, *values))
            before = after
        return found[::-1]
