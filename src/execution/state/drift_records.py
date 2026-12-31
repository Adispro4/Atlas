"""What the drift check measured, asked and did, in ``live_state.sqlite`` (R73, R94, R101, R103).

The size of new positions and a pause follow from these records, so they are
kept with the positions. The dashboard reads them, and only ``live.py`` writes.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.drift import Level, Standing


if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Mapping, Sequence

    from src.core.drift import DriftAnswer


__all__: list[str] = ["DDLS", "DriftRecords", "OrderCost", "Session"]

DDLS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS drift_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_name TEXT NOT NULL,
        release_id TEXT NOT NULL,
        session_date TEXT NOT NULL,
        measured_at TEXT NOT NULL,
        begins INTEGER NOT NULL,
        capital REAL NOT NULL,
        totals TEXT NOT NULL,
        daily_return REAL,
        fall REAL NOT NULL DEFAULT 0,
        highest_on TEXT,
        look_limit REAL,
        act_limit REAL,
        level INTEGER NOT NULL DEFAULT 0,
        signs TEXT NOT NULL DEFAULT '[]',
        told INTEGER NOT NULL DEFAULT 0,
        deepest REAL NOT NULL DEFAULT 0,
        could_open INTEGER NOT NULL DEFAULT 0,
        score REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_drift_sessions_strategy ON drift_sessions (strategy_name, id)",
    """
    CREATE TABLE IF NOT EXISTS drift_prompts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_name TEXT NOT NULL,
        release_id TEXT NOT NULL,
        raised_at TEXT NOT NULL,
        session_date TEXT NOT NULL,
        level INTEGER NOT NULL,
        reason TEXT NOT NULL,
        done TEXT,
        answered_at TEXT,
        answer TEXT,
        note TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS size_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_name TEXT NOT NULL,
        changed_at TEXT NOT NULL,
        factor REAL NOT NULL,
        reason TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS position_sizes (
        strategy_name TEXT NOT NULL,
        symbol TEXT NOT NULL,
        factor REAL NOT NULL,
        full_quantity REAL NOT NULL,
        sent_quantity REAL NOT NULL,
        PRIMARY KEY (strategy_name, symbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS drift_orders (
        perm_id INTEGER PRIMARY KEY,
        strategy_name TEXT NOT NULL,
        release_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        session_date TEXT NOT NULL,
        reference_price REAL NOT NULL,
        fill_price REAL NOT NULL,
        cost_bps REAL NOT NULL,
        assumed_bps REAL NOT NULL
    )
    """,
)
"""``drift_sessions`` has one row for each check. A row with ``begins`` starts the measuring and has no return.
``totals`` is what each symbol earned until then, by which the next check knows the difference.
``told`` and ``deepest`` are the ``Standing`` of ``src/core/drift.py``.

``drift_prompts.answer`` is a ``DriftAnswer``, or ``replaced`` by a higher level or a new release.
``size_changes`` has the share of the full size that new positions get from then on.
``position_sizes`` has a row only for a position that was opened smaller than its strategy wanted.
"""


@dataclass(frozen=True)
class Session:
    """One check of one strategy."""

    day: date
    capital: float
    """What the strategy could work with at that moment, in the base currency."""
    totals: Mapping[str, float]
    """What each symbol earned since the strategy first traded, in the base currency."""
    begins: bool = False
    daily_return: float | None = None
    fall: float = 0.0
    highest_on: date | None = None
    limits: tuple[float, float] | None = None
    level: Level = Level.AS_EXPECTED
    signs: Sequence[str] = ()
    standing: Standing = field(default_factory=Standing)
    could_open: bool = False
    """Whether it could open positions in full size on that day."""
    score: float | None = None


@dataclass(frozen=True)
class OrderCost:
    """What one order cost against the price that the backtest would have used."""

    perm_id: int
    symbol: str
    day: date
    reference: float
    price: float
    cost_bps: float
    assumed_bps: float


class DriftRecords:
    """Reads and writes the tables. Runs in the asyncio thread, on the connection of ``StatePersistence``."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection

    # ── Checks ───────────────────────────────────────────────────────────

    def must_begin(self, name: str, release_id: str) -> bool:
        """Whether the measuring starts with the next check: a new release, or resumed after a pause by the check."""
        row = self._conn.execute(
            "SELECT MAX(measured_at) FROM drift_sessions WHERE strategy_name = ? AND release_id = ? AND begins",
            (name, release_id),
        ).fetchone()
        since = self._conn.execute(
            "SELECT measuring_since FROM strategy_state WHERE strategy_name = ?", (name,)
        ).fetchone()
        return row[0] is None or (since is not None and since[0] is not None and since[0] > row[0])

    def sessions(self, name: str, release_id: str) -> list[Session]:
        """The checks of this release, oldest first."""
        rows = self._conn.execute(
            "SELECT session_date, capital, totals, begins, daily_return, fall, highest_on, look_limit, act_limit, "
            "level, signs, told, deepest, could_open, score FROM drift_sessions "
            "WHERE strategy_name = ? AND release_id = ? ORDER BY id",
            (name, release_id),
        )
        return [
            Session(
                day=date.fromisoformat(day),
                capital=capital,
                totals=json.loads(totals),
                begins=bool(begins),
                daily_return=daily_return,
                fall=fall,
                highest_on=date.fromisoformat(highest_on) if highest_on else None,
                limits=(look, act) if look is not None else None,
                level=Level(level),
                signs=json.loads(signs),
                standing=Standing(Level(told), deepest),
                could_open=bool(could_open),
                score=score,
            )
            for (
                day,
                capital,
                totals,
                begins,
                daily_return,
                fall,
                highest_on,
                look,
                act,
                level,
                signs,
                told,
                deepest,
                could_open,
                score,
            ) in rows
        ]

    def add_session(self, name: str, release_id: str, session: Session) -> None:
        """Save one check. The caller commits."""
        look, act = session.limits or (None, None)
        self._conn.execute(
            "INSERT INTO drift_sessions (strategy_name, release_id, session_date, measured_at, begins, capital, totals, "
            "daily_return, fall, highest_on, look_limit, act_limit, level, signs, told, deepest, could_open, score) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                release_id,
                session.day.isoformat(),
                _now(),
                int(session.begins),
                session.capital,
                json.dumps(dict(session.totals), sort_keys=True),
                session.daily_return,
                session.fall,
                session.highest_on.isoformat() if session.highest_on else None,
                look,
                act,
                int(session.level),
                json.dumps(list(session.signs)),
                int(session.standing.told),
                session.standing.deepest,
                int(session.could_open),
                session.score,
            ),
        )

    # ── Prompts ──────────────────────────────────────────────────────────

    def ask(self, name: str, release_id: str, day: date, level: Level, reason: str, done: str | None) -> None:
        """Save a prompt in place of the open one, if there is one. The caller commits."""
        self.replace_prompts(name)
        self._conn.execute(
            "INSERT INTO drift_prompts (strategy_name, release_id, raised_at, session_date, level, reason, done) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, release_id, _now(), day.isoformat(), int(level), reason, done),
        )

    def replace_prompts(self, name: str, *, but_of: str | None = None) -> None:
        """Close open prompts that no longer count: all, or those of other releases than *but_of*. The caller commits."""
        self._conn.execute(
            "UPDATE drift_prompts SET answered_at = ?, answer = 'replaced' "
            "WHERE strategy_name = ? AND answer IS NULL AND release_id IS NOT ?",
            (_now(), name, but_of),
        )

    def open_prompt(self, name: str) -> int | None:
        """ID of the prompt that waits for an answer."""
        row = self._conn.execute(
            "SELECT id FROM drift_prompts WHERE strategy_name = ? AND answer IS NULL ORDER BY id DESC LIMIT 1", (name,)
        ).fetchone()
        return int(row[0]) if row is not None else None

    def answer(self, prompt_id: int, answer: DriftAnswer, note: str) -> None:
        """Save what the operator decided."""
        with self._conn:
            self._conn.execute(
                "UPDATE drift_prompts SET answered_at = ?, answer = ?, note = ? WHERE id = ? AND answer IS NULL",
                (_now(), answer, note or None, prompt_id),
            )

    # ── Sizes ────────────────────────────────────────────────────────────

    def size_factors(self) -> dict[str, Decimal]:
        """The share of the full size that new positions of a strategy get, if it is not the whole."""
        rows = self._conn.execute(
            "SELECT strategy_name, factor FROM size_changes WHERE id IN (SELECT MAX(id) FROM size_changes "
            "GROUP BY strategy_name)"
        )
        return {name: Decimal(str(factor)) for name, factor in rows if factor != 1}

    def change_size(self, name: str, factor: Decimal, reason: str) -> None:
        """Save the share of the full size for new positions from now on. The caller commits."""
        self._conn.execute(
            "INSERT INTO size_changes (strategy_name, changed_at, factor, reason) VALUES (?, ?, ?, ?)",
            (name, _now(), float(factor), reason),
        )

    def position_sizes(self) -> dict[tuple[str, str], tuple[Decimal, Decimal, Decimal]]:
        """Factor, full and sent quantity of each position that was opened smaller than its strategy wanted."""
        rows = self._conn.execute(
            "SELECT strategy_name, symbol, factor, full_quantity, sent_quantity FROM position_sizes"
        )
        return {
            (name, symbol): (Decimal(str(factor)), Decimal(str(full)), Decimal(str(sent)))
            for name, symbol, factor, full, sent in rows
        }

    def save_position_size(self, name: str, symbol: str, size: tuple[Decimal, Decimal, Decimal] | None) -> None:
        """Replace the row of a position, or remove it with ``None``."""
        with self._conn:
            if size is None:
                self._conn.execute("DELETE FROM position_sizes WHERE strategy_name = ? AND symbol = ?", (name, symbol))
            else:
                self._conn.execute(
                    "INSERT OR REPLACE INTO position_sizes (strategy_name, symbol, factor, full_quantity, sent_quantity) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (name, symbol, *(float(value) for value in size)),
                )

    # ── Orders ───────────────────────────────────────────────────────────

    def add_costs(self, name: str, release_id: str, costs: Sequence[OrderCost]) -> None:
        """Save what orders cost. One that is known already is replaced. The caller commits."""
        self._conn.executemany(
            "INSERT OR REPLACE INTO drift_orders (perm_id, strategy_name, release_id, symbol, session_date, "
            "reference_price, fill_price, cost_bps, assumed_bps) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    cost.perm_id,
                    name,
                    release_id,
                    cost.symbol,
                    cost.day.isoformat(),
                    cost.reference,
                    cost.price,
                    cost.cost_bps,
                    cost.assumed_bps,
                )
                for cost in costs
            ],
        )

    def costs(self, name: str, release_id: str) -> list[tuple[float, float]]:
        """Real and assumed cost of each order of this release, oldest first."""
        return [
            (real, assumed)
            for real, assumed in self._conn.execute(
                "SELECT cost_bps, assumed_bps FROM drift_orders WHERE strategy_name = ? AND release_id = ? "
                "ORDER BY session_date, perm_id",
                (name, release_id),
            )
        ]

    # ── What the check needs of other tables ─────────────────────────────

    def taken(self, name: str, view: str) -> dict[str, Decimal]:
        """What each symbol earned in *view* by what was sold or bought back, after all its commissions."""
        view = view.lower()
        earned: defaultdict[str, Decimal] = defaultdict(Decimal)
        for symbol, *amounts, commission in self._conn.execute(
            f"SELECT symbol, price_pnl_{view}, currency_pnl_{view}, commission_{view} "  # noqa: S608 - GBP or USD
            "FROM strategy_trades WHERE strategy_name = ?",
            (name,),
        ):
            earned[symbol] += sum(Decimal(str(amount or 0)) for amount in amounts) - Decimal(str(commission or 0))
        return dict(earned)

    def fills(self, name: str, since: datetime, until: datetime) -> list[tuple[str, int, str, float, float]]:
        """Symbol, order, side, shares and price of each fill from *since* until before *until*."""
        return [
            (symbol, perm_id, side, quantity, price)
            for symbol, perm_id, side, quantity, price in self._conn.execute(
                "SELECT symbol, perm_id, side, quantity, fill_price FROM strategy_trades "
                "WHERE strategy_name = ? AND trade_time >= ? AND trade_time < ? ORDER BY id",
                (name, since.isoformat(), until.isoformat()),
            )
        ]

    def closing_times(self, name: str, release_id: str, since: datetime) -> list[tuple[str, datetime]]:
        """Symbol and time of each fill that closed or reduced a position."""
        return [
            (symbol, datetime.fromisoformat(when))
            for symbol, when in self._conn.execute(
                "SELECT symbol, trade_time FROM strategy_trades WHERE strategy_name = ? AND release_id = ? "
                "AND exit_reason IS NOT NULL AND trade_time >= ? ORDER BY id",
                (name, release_id, since.isoformat()),
            )
        ]


def _now() -> str:
    return datetime.now(UTC).isoformat()
