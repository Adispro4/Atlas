"""Keeps the files of one account to one trading process.

Paper, live and dry run each have their own databases, log, API port, client
ID and kill switch file. Sharing any of them would mix two accounts, so the
process that starts second is refused.
"""

from __future__ import annotations

import socket
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from src.core.errors import ConfigurationError
from src.core.file_lock import FileLock
from src.core.run_window import trading_lock


if TYPE_CHECKING:
    from src.core.config import SystemConfig


__all__: list[str] = ["AccountFiles"]

_LOCK_TIMEOUT_SECONDS: float = 1.0
"""The dashboard looks at a lock for an instant, which must not stop a start."""


class AccountFiles:
    """The claim of one trading process on the files of its account.

    ``claim()`` raises ``ConfigurationError`` if another process uses one of
    them, or if the state database belongs to another trading mode. The claim
    ends with ``release()`` or with the process.
    """

    def __init__(self, config: SystemConfig) -> None:
        self._mode = config.ibkr.trading_mode
        self._state_db = Path(config.storage.live_state_db).resolve()
        self._audit_db = Path(config.storage.audit_db).resolve()
        self._api_port = config.monitoring.api_port
        self._locks: list[FileLock] = []

    def claim(self) -> None:
        """Reserve the files, before anything reads or writes them."""
        if self._state_db == self._audit_db:
            msg = f"storage.live_state_db and storage.audit_db are the same file: {self._state_db}"
            raise ConfigurationError(msg)
        try:
            # One process per mode, because the mode decides the client ID and the kill switch file.
            self._lock(trading_lock(self._mode), f"{self._mode} trading")
            for database in (self._state_db, self._audit_db):
                self._lock(FileLock(database.with_name(f".{database.name}.lock")), str(database))
            self._check_mode_of_state()
            self._check_port()
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        """Let another process use the files."""
        while self._locks:
            self._locks.pop().release()

    def _lock(self, lock: FileLock, what: str) -> None:
        if not lock.acquire(_LOCK_TIMEOUT_SECONDS):
            msg = f"Another process already uses {what}. Each account needs files of its own."
            raise ConfigurationError(msg)
        self._locks.append(lock)

    def _check_mode_of_state(self) -> None:
        """Refuse the positions and limits of another account."""
        if not self._state_db.exists():
            return
        try:
            with closing(sqlite3.connect(f"{self._state_db.as_uri()}?mode=ro", uri=True, timeout=5.0)) as connection:
                known = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_state'"
                ).fetchone()
                row = connection.execute("SELECT trading_mode FROM session_state").fetchone() if known else None
        except sqlite3.Error as exc:
            msg = f"Cannot read which account {self._state_db} belongs to: {exc}"
            raise ConfigurationError(msg) from exc
        if row is not None and row[0] != self._mode:
            msg = (
                f"{self._state_db} belongs to {row[0]} trading, and this process trades {self._mode}. "
                f"Set storage.live_state_db to a file of its own."
            )
            raise ConfigurationError(msg)

    def _check_port(self) -> None:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
            if sys.platform != "win32":
                # As the API server itself does, so that a restart is not refused for a connection just closed.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", self._api_port))
            except OSError as exc:
                msg = f"monitoring.api_port {self._api_port} is in use: {exc}. Each account needs a port of its own."
                raise ConfigurationError(msg) from exc
