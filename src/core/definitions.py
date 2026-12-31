"""Stored versions of the strategies that were built from components.

They are in ``strategy_definitions`` of the research database. A version never
changes. Saving adds one, and deleting only hides the strategy. A backtest and a
release hold their own full copy, so nothing here decides what trades.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.core.releases import open_read_only


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


__all__: list[str] = ["BUILT_FILES", "DefinitionStore", "StoredDefinition"]

BUILT_FILES = frozenset({"built_single", "built_ranked"})
"""The files in ``src/strategy/implementations`` that trade every strategy built from components."""

_TIMEOUT_SECONDS = 5.0
_COLUMNS = (
    "name, version, kind, symbol, schedule, definition, idea, note, created_by, batch, copied_from, created_at, "
    "deleted_at"
)
_TABLE = """
CREATE TABLE IF NOT EXISTS strategy_definitions (
    name TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL, schedule TEXT NOT NULL,
    definition TEXT NOT NULL, idea TEXT NOT NULL, note TEXT NOT NULL, created_by TEXT NOT NULL, batch TEXT,
    copied_from TEXT, created_at TEXT NOT NULL, deleted_at TEXT, PRIMARY KEY (name, version)
)
"""


@dataclass(frozen=True)
class StoredDefinition:
    """One version of a built strategy."""

    name: str
    version: int
    kind: str
    """``single`` or ``ranked``."""
    symbol: str
    schedule: str
    definition: Mapping[str, Any]
    """The parameters of the strategy, see ``src/strategy/definition.py``."""
    idea: str = ""
    note: str = ""
    created_by: str = "operator"
    batch: str | None = None
    copied_from: str | None = None
    """Name and version that it was copied from, such as ``ko_pullback 3``."""
    created_at: str = ""
    deleted_at: str | None = None

    @property
    def file(self) -> str:
        """The file in ``src/strategy/implementations`` that trades it."""
        return f"built_{self.kind}"


class DefinitionStore:
    """Reads and adds versions. Reading creates nothing. Every method can raise ``sqlite3.Error``."""

    def __init__(self, database: Path) -> None:
        self._database = database

    def save(self, new: StoredDefinition) -> StoredDefinition:
        """Add *new* as the next version, and return it. If nothing differs from the newest one, return that."""
        self._database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS, isolation_level=None)) as connection:
            connection.execute(_TABLE)
            connection.execute("BEGIN IMMEDIATE")  # two savers must not take the same number
            try:
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM strategy_definitions WHERE name = ? ORDER BY version DESC LIMIT 1",  # noqa: S608
                    (new.name,),
                ).fetchall()
                newest = _stored(rows[0]) if rows else None
                if newest is not None and newest.deleted_at is None and _what_trades(newest) == _what_trades(new):
                    connection.execute("ROLLBACK")
                    return newest
                version = 1 if newest is None else newest.version + 1
                values = (
                    new.name,
                    version,
                    new.kind,
                    new.symbol,
                    new.schedule,
                    json.dumps(new.definition, sort_keys=True),
                    new.idea,
                    new.note,
                    new.created_by,
                    new.batch,
                    new.copied_from,
                    datetime.now(UTC).isoformat(),
                    None,
                )
                connection.execute(
                    f"INSERT INTO strategy_definitions ({_COLUMNS}) VALUES ({', '.join('?' * len(values))})",  # noqa: S608
                    values,
                )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        saved = self.get(new.name, version)
        if saved is None:
            msg = f"version {version} of {new.name} was not saved"
            raise sqlite3.DatabaseError(msg)
        return saved

    def get(self, name: str, version: int | None = None) -> StoredDefinition | None:
        """One version, the newest without a number. A deleted strategy is only found by its number."""
        if version is not None:
            rows = self._read("WHERE name = ? AND version = ?", name, version)
        else:
            rows = self._read("WHERE name = ? ORDER BY version DESC LIMIT 1", name)
        found = _stored(rows[0]) if rows else None
        return None if found is not None and version is None and found.deleted_at is not None else found

    def versions(self, name: str) -> list[StoredDefinition]:
        """Every version, the newest first."""
        return [_stored(row) for row in self._read("WHERE name = ? ORDER BY version DESC", name)]

    def origin(self, name: str) -> str:
        """The strategy that *name* was first copied from, over any number of copies. *name* itself if it was not."""
        seen = {name}
        while versions := self.versions(name):
            source = versions[-1].copied_from
            if source is None or (before := source.rpartition(" ")[0]) in seen:
                break
            seen.add(before)
            name = before
        return name

    def newest(self) -> list[StoredDefinition]:
        """The newest version of each strategy that is not deleted, by name."""
        rows = self._read(
            "AS one WHERE deleted_at IS NULL AND version = "
            "(SELECT MAX(version) FROM strategy_definitions WHERE name = one.name) ORDER BY name"
        )
        return [_stored(row) for row in rows]

    def names(self) -> list[str]:
        """The strategies that are not deleted, without reading what they hold."""
        if not self._database.exists():
            return []
        with closing(open_read_only(self._database)) as connection:
            known = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'strategy_definitions'").fetchone()
            if known is None:
                return []
            rows = connection.execute(
                "SELECT name FROM strategy_definitions AS one WHERE deleted_at IS NULL AND version = "
                "(SELECT MAX(version) FROM strategy_definitions WHERE name = one.name) ORDER BY name"
            ).fetchall()
        return [name for (name,) in rows]

    def delete(self, name: str) -> bool:
        """Hide a strategy. Its versions stay, and saving under the name goes on with their numbers."""
        if self.get(name) is None:
            return False
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(
                "UPDATE strategy_definitions SET deleted_at = ? WHERE name = ? AND deleted_at IS NULL",
                (datetime.now(UTC).isoformat(), name),
            )
        return True

    def _read(self, tail: str, *values: object) -> list[tuple[Any, ...]]:
        if not self._database.exists():
            return []
        with closing(open_read_only(self._database)) as connection:
            known = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'strategy_definitions'").fetchone()
            if known is None:
                return []
            return connection.execute(f"SELECT {_COLUMNS} FROM strategy_definitions {tail}", values).fetchall()  # noqa: S608


def _what_trades(item: StoredDefinition) -> tuple[object, ...]:
    return item.kind, item.symbol, item.schedule, json.dumps(item.definition, sort_keys=True), item.idea


def _stored(row: tuple[Any, ...]) -> StoredDefinition:
    values = list(row)
    values[5] = json.loads(values[5])
    return StoredDefinition(*values)
