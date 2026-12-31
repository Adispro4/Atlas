"""What paper trading has shown about a release, and what is missing before it may go live (R72, R93).

``research.py go-live`` decides by this, and the page shows the same. All of it
was measured before: the comparisons with the backtest and the incidents by the
dashboard (``dashboard.sqlite``), the drift check by ``live.py``
(``live_state.sqlite``). It is only read here.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core.backtest_results import BacktestStore
from src.core.drift import Level
from src.core.paper_step import PaperProgress, PaperRules, progress, trades_needed
from src.core.releases import ReleaseError, open_read_only


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.core.config import PromotionConfig, SystemConfig
    from src.core.releases import Release


__all__: list[str] = ["Compared", "Criterion", "PaperEvidence", "backtest_of", "compared", "paper_evidence", "rules_of"]

_BACKTEST_CHECK = "backtest"
"""``incident_checks.Check.BACKTEST``, as the key of an incident begins."""
_CHECKS_AHEAD = 1
"""Days of the drift check that the comparison may lack. The prices of a day are stored on the morning after it."""
_OLD_CHECK = timedelta(days=7)
"""A drift check that is this much older than the comparison says nothing about today."""


@dataclass(frozen=True)
class Criterion:
    """One thing that must be so before a release goes live."""

    name: str
    passed: bool
    text: str


@dataclass(frozen=True)
class Compared:
    """The newest comparison of a release with its backtest."""

    last_day: date | None = None
    days: int = 0
    trades: int = 0
    """Complete ones that match, or rebalances."""
    open_differences: int = 0
    """Without a known reason, and without an incident that was marked as solved."""
    problem: str | None = None
    """Why there is none, or why the last replay did not work."""


@dataclass(frozen=True)
class PaperEvidence:
    """Everything that ``go-live`` wants to know about the paper step."""

    criteria: Sequence[Criterion]
    progress: PaperProgress | None = None
    counts: Mapping[str, Any] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return bool(self.criteria) and all(item.passed for item in self.criteria)


# ── The comparison with the backtest ─────────────────────────────────────────


def compared(dashboard_db: Path, mode: str, release: Release) -> Compared:
    """How *release* did against its backtest in the account of *mode*. Raises ``sqlite3.Error`` or ``ValueError``."""
    if not dashboard_db.exists():
        return Compared(problem=f"nothing was compared, because the dashboard has not run yet ({dashboard_db})")
    with closing(open_read_only(dashboard_db)) as connection:
        rows = connection.execute(
            "SELECT first_day, last_day, counts, differences, problem FROM comparisons "
            "WHERE account = ? AND release_id = ? ORDER BY at DESC, last_day DESC",
            (mode, release.release_id),
        ).fetchall()
        solved = {
            key
            for (key,) in connection.execute(
                "SELECT key FROM incidents WHERE account = ? AND strategy = ? AND check_name = ? AND status = 'solved'",
                (mode, release.name, _BACKTEST_CHECK),
            )
        }
    good = [row for row in rows if row[0] is not None]
    if not good:
        return Compared(problem=rows[0][4] if rows else "it was not compared with its backtest yet")
    _, last_day, counts, differences, _ = max(good, key=lambda row: row[1])
    counts = json.loads(counts)
    unsolved = [
        item
        for item in json.loads(differences)
        if not item["explained"] and item["follows"] is None and _key(release.name, item) not in solved
    ]
    return Compared(
        last_day=date.fromisoformat(last_day),
        days=int(counts["days"]),
        trades=int(counts["trades"]),
        open_differences=len(unsolved),
        problem=rows[0][4],
    )


def _key(name: str, difference: Mapping[str, Any]) -> str:
    """The key of the incident that a difference became, see ``incident_checks.key_of()``."""
    return "|".join(
        (
            _BACKTEST_CHECK,
            str(difference["day"]),
            name,
            str(difference["symbol"] or ""),
            f"{difference['kind']}-{difference['title']}",
        )
    )


# ── The numbers that follow from the backtest ────────────────────────────────


def rules_of(settings: PromotionConfig) -> PaperRules:
    return PaperRules(
        settings.paper_trading_days,
        settings.paper_months,
        settings.paper_months_slow,
        settings.paper_least_trades,
        settings.paper_most_trades,
    )


def backtest_of(database: Path, release: Release, rules: PaperRules) -> tuple[int, int, date, date]:
    """Trades needed, trades of the backtest behind the release, and its first and last day.

    Raises ``ValueError`` if that backtest is not there.
    """
    store = BacktestStore(database)
    run = store.run(release.run_id)
    if run is None or run.first_day is None or run.last_day is None:
        msg = f"the backtest behind the release, run {release.run_id}, is not there"
        raise ValueError(msg)
    strategy = release.form.strategy
    if release.form.kind == "universe":
        count = store.order_days(run.run_id, strategy)
    else:
        # A closing is a day on which a symbol was sold back, however many trades that took.
        closed = Counter(
            (row["symbol"], row["exit_day"]) for row in store.trades(run.run_id) if row["strategy"] == strategy
        )
        count = len(closed)
    first, last = date.fromisoformat(run.first_day), date.fromisoformat(run.last_day)
    return trades_needed(count, first, last, slow=release.form.schedule != "daily", rules=rules), count, first, last


# ── All criteria ─────────────────────────────────────────────────────────────


def paper_evidence(release: Release, config: SystemConfig, dashboard_db: Path, *, today: date) -> PaperEvidence:
    """What the paper account of *config* has shown about *release*.

    Raises ``ReleaseError`` if something cannot be read, because then nobody knows.
    """
    try:
        rules = rules_of(config.promotion)
        needed, count, first, last = backtest_of(Path(config.storage.strategy_registry_db), release, rules)
        found = compared(dashboard_db, "paper", release)
        checks = _drift_checks(Path(config.storage.live_state_db), release)
        prompts = _open_prompts(Path(config.storage.live_state_db), release)
        incidents = _open_incidents(dashboard_db, release.name)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        msg = f"what paper trading has shown about {release.name} cannot be read: {exc}"
        raise ReleaseError(msg) from exc
    reached = progress(
        rules,
        needed=needed,
        backtest_trades=count,
        first_day=first,
        last_day=last,
        days=found.days,
        trades=found.trades,
        open_differences=found.open_differences,
        today=today,
    )
    what = "rebalances" if release.form.kind == "universe" else "trades"
    return PaperEvidence(
        [
            Criterion(
                "trading days",
                reached.days >= reached.days_needed,
                f"{reached.days} of {reached.days_needed} trading days on paper",
            ),
            Criterion(
                f"matching {what}",
                reached.trades >= reached.trades_needed,
                f"{reached.trades} of {reached.trades_needed} complete {what} that match the backtest",
            ),
            _comparison(found, checks),
            Criterion("incidents", not incidents, _incident_words(incidents)),
            _drift(release, checks, prompts, found.last_day),
        ],
        reached,
    )


def _comparison(found: Compared, checks: Sequence[_DriftCheck]) -> Criterion:
    name = "like the backtest"
    if found.problem is not None or found.last_day is None:
        return Criterion(name, passed=False, text=f"the last comparison with the backtest is missing: {found.problem}")
    if found.open_differences:
        text = f"{_count(found.open_differences, 'difference')} from the backtest without an explanation"
        return Criterion(name, passed=False, text=text)
    # Otherwise a fault of the last days would go unnoticed.
    if len({check.day for check in checks if check.day > found.last_day}) > _CHECKS_AHEAD:
        return Criterion(name, passed=False, text=f"compared with the backtest only until {found.last_day}")
    return Criterion(name, passed=True, text=f"no open difference from the backtest until {found.last_day}")


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


# ── Incidents ────────────────────────────────────────────────────────────────


def _open_incidents(dashboard_db: Path, name: str) -> list[tuple[str, str]]:
    """Day and strategy of each open incident of *name*, or of the whole paper account."""
    if not dashboard_db.exists():
        return []  # the comparison says that the dashboard has not run
    with closing(open_read_only(dashboard_db)) as connection:
        return connection.execute(
            "SELECT day, strategy FROM incidents WHERE account = 'paper' AND status = 'open' "
            "AND strategy IN (?, '') ORDER BY day DESC",
            (name,),
        ).fetchall()


def _incident_words(incidents: Sequence[tuple[str, str]]) -> str:
    if not incidents:
        return "no open incident"
    days = ", ".join(list(dict.fromkeys(day for day, _ in incidents))[:3])
    return f"{_count(len(incidents), 'incident')} open, the newest of {days}. Solve them on the Incidents page"


# ── The drift check ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _DriftCheck:
    day: date
    begins: bool
    has_limits: bool
    level: Level
    signs: tuple[str, ...]


def _drift_checks(state_db: Path, release: Release) -> list[_DriftCheck]:
    """The checks of *release*, oldest first."""
    with closing(open_read_only(state_db)) as connection:
        rows = connection.execute(
            "SELECT session_date, begins, look_limit, level, signs FROM drift_sessions "
            "WHERE strategy_name = ? AND release_id = ? ORDER BY id",
            (release.name, release.release_id),
        ).fetchall()
    return [
        _DriftCheck(date.fromisoformat(day), bool(begins), look is not None, Level(level), tuple(json.loads(signs)))
        for day, begins, look, level, signs in rows
    ]


def _open_prompts(state_db: Path, release: Release) -> int:
    with closing(open_read_only(state_db)) as connection:
        [(count,)] = connection.execute(
            "SELECT COUNT(*) FROM drift_prompts WHERE strategy_name = ? AND release_id = ? AND answer IS NULL",
            (release.name, release.release_id),
        ).fetchall()
    return int(count)


def _drift(release: Release, checks: Sequence[_DriftCheck], prompts: int, compared_until: date | None) -> Criterion:
    """Whether number, cost and result of the trades are inside what the backtest makes likely."""
    name = "as expected"
    measured = [check for check in checks if not check.begins]
    if release.expected is None:
        text = "the release was made before the drift check, so nobody knows what to expect. Promote it to paper again"
    elif not measured:
        text = "the drift check has not measured it yet"
    elif not measured[-1].has_limits:
        text = "its backtest has too few unseen days to say which results are likely"
    elif measured[-1].level is not Level.AS_EXPECTED:
        text = f"the drift check of {measured[-1].day} asks for a look: " + (
            "; ".join(measured[-1].signs) or "it has fallen further than its backtest makes likely"
        )
    elif compared_until is not None and compared_until - measured[-1].day > _OLD_CHECK:
        text = f"the drift check has not measured it since {measured[-1].day}"
    elif prompts:
        text = "a question of the drift check is not answered yet. Answer it on the Overview"
    else:
        text = f"number, cost and result of its trades are as its backtest makes likely, until {measured[-1].day}"
        return Criterion(name, passed=True, text=text)
    return Criterion(name, passed=False, text=text)
