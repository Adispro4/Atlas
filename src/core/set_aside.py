"""Versions of strategies that Adam does not want to follow any further, with the reason (R74).

Nothing is deleted. A version that is set aside cannot be promoted. The next
version of the strategy starts afresh. A strategy whose check on unseen data
did not pass counts as set aside without an entry here, because the check says so.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.core.releases import ReleaseError, ReleaseStore, open_read_only


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["MAX_REASON", "SetAside", "SetAsideStore"]

MAX_REASON = 500
_TIMEOUT_SECONDS = 5.0
_TABLE = """
CREATE TABLE IF NOT EXISTS strategies_set_aside (
    id INTEGER PRIMARY KEY, strategy TEXT NOT NULL, version INTEGER NOT NULL, reason TEXT NOT NULL,
    created_by TEXT NOT NULL, created_at TEXT NOT NULL, taken_back_at TEXT
)
"""


@dataclass(frozen=True)
class SetAside:
    """One decision to set a version aside."""

    strategy: str
    version: int
    reason: str
    created_by: str
    created_at: str


class SetAsideStore:
    """Reads and saves the decisions. Reading creates nothing. Every method can raise ``sqlite3.Error``."""

    def __init__(self, database: Path) -> None:
        self._database = database

    def add(self, strategy: str, version: int, reason: str, *, created_by: str = "operator") -> None:
        """Set a version aside. Raises ``ValueError`` without a reason, or while the strategy has a release in use."""
        reason = reason.strip()
        if not reason or len(reason) > MAX_REASON:
            msg = f"say why, in at most {MAX_REASON} characters"
            raise ValueError(msg)
        if self.get(strategy, version) is not None:
            msg = f"version {version} of {strategy} is set aside already"
            raise ValueError(msg)
        in_use = {
            name
            for level in ("paper", "live")
            for name in _releases_of(ReleaseStore.for_mode(self._database, level), strategy)
        }
        if releases := sorted(in_use):
            msg = f"{strategy} is released for trading as {', '.join(releases)}. Retire it first"
            raise ValueError(msg)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(_TABLE)
            connection.execute(
                "INSERT INTO strategies_set_aside (strategy, version, reason, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (strategy, version, reason, created_by, datetime.now(UTC).isoformat()),
            )

    def take_back(self, strategy: str, version: int) -> None:
        """Undo the decision, which stays in the database. Raises ``ValueError`` if there is none."""
        if self.get(strategy, version) is None:
            msg = f"version {version} of {strategy} is not set aside"
            raise ValueError(msg)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(
                "UPDATE strategies_set_aside SET taken_back_at = ? "
                "WHERE strategy = ? AND version = ? AND taken_back_at IS NULL",
                (datetime.now(UTC).isoformat(), strategy, version),
            )

    def get(self, strategy: str, version: int) -> SetAside | None:
        """The decision that holds for this version."""
        if not self._database.exists():
            return None
        with closing(open_read_only(self._database)) as connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'strategies_set_aside'"
            ).fetchone():
                return None
            row = connection.execute(
                "SELECT strategy, version, reason, created_by, created_at FROM strategies_set_aside "
                "WHERE strategy = ? AND version = ? AND taken_back_at IS NULL ORDER BY id DESC LIMIT 1",
                (strategy, version),
            ).fetchone()
        return None if row is None else SetAside(*row)


def _releases_of(store: ReleaseStore, strategy: str) -> list[str]:
    """Names of the releases in use that trade *strategy*. A damaged one counts if it has its name."""
    found = []
    for name in store.names():
        try:
            traded = store.get(name).form.strategy
        except ReleaseError:
            traded = name
        if traded == strategy:
            found.append(name)
    return found
