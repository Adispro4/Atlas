"""Database connection helpers — shared audit DB patterns.

Provides ``open_audit_connection()`` for opening SQLite audit database
connections with the mandatory WAL journal mode and synchronous=NORMAL
pragmas required by ``execution_live.md`` §6 and ``tech_constraints.md``.

Dependency constraints:
  - ``src/core/`` MUST NOT import from ``src/gateway/``, ``src/execution/``,
    ``src/backtest/``, or ``src/dashboard/`` (architecture.md §4).
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["open_audit_connection"]


def open_audit_connection(path: Path) -> sqlite3.Connection:
    """Open an audit DB connection with WAL + synchronous=NORMAL.

    Sets ``PRAGMA journal_mode=WAL`` and ``PRAGMA synchronous=NORMAL``
    on the returned connection, matching the pattern required by
    ``execution_live.md`` §6 (write-ahead guarantee) and
    ``tech_constraints.md`` §7 (SR-06).

    Parameters
    ----------
    path
        Filesystem path to the SQLite database file.

    Returns
    -------
    sqlite3.Connection
        An open connection with WAL + NORMAL pragmas applied.

    Raises
    ------
    sqlite3.Error
        If the database cannot be opened or pragmas fail.
    """
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn
