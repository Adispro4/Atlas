"""Structured JSON logging with dual-storage routing.

Provides the sole setup path for the logging network. No
logging.basicConfig() or print() permitted anywhere in the codebase.
"""

import json
import logging
import logging.handlers
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.core.errors import ConfigurationError


__all__: list[str] = ["configure_logging"]

logger = logging.getLogger(__name__)

_MAX_MB_LOWER: int = 1
_MAX_MB_UPPER: int = 1000
_RETENTION_DAYS_LOWER: int = 1
_RETENTION_DAYS_UPPER: int = 365


class StructuredJSONFormatter(logging.Formatter):
    """Emit each log record as a single JSON line with domain tag.

    Output fields: timestamp (ISO 8601 UTC), level, domain, module,
    function, line, message, and optionally exception.
    """

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, object] = {
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "level": record.levelname,
            "domain": getattr(record, "domain", "[SYSTEM.CORE]"),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0] is not None:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry, default=str)


def _init_audit_db(audit_db_path: Path) -> sqlite3.Connection:
    """Create audit database with signal_audit table and indexes.

    Uses WAL journal mode and PRAGMA synchronous = NORMAL (SR-06).

    Parameters
    ----------
    audit_db_path : Path
        Path to the audit SQLite database file.

    Returns
    -------
    sqlite3.Connection
        Open connection with WAL mode enabled.

    Raises
    ------
    ConfigurationError
        If the database cannot be created or initialized.
    """
    try:
        audit_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(audit_db_path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS signal_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                domain_tag TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_signal_audit_strategy
                ON signal_audit(strategy_name, timestamp);

            CREATE INDEX IF NOT EXISTS idx_signal_audit_event_type
                ON signal_audit(event_type, timestamp);
        """)
        conn.commit()
        return conn
    except (sqlite3.Error, OSError) as exc:
        raise ConfigurationError(f"Failed to initialize audit database at '{audit_db_path}': {exc}") from exc


def configure_logging(
    log_dir: Path,
    level: str,
    max_mb: int,
    retention_days: int,
    *,
    audit_db_path: Path | None = None,
) -> sqlite3.Connection | None:
    """Configure the centralized logging network. Called once at startup.

    This is the SOLE setup path for logging. No logging.basicConfig()
    or print() permitted anywhere in the codebase.

    Parameters
    ----------
    log_dir : Path
        Directory for rotating log files. Created if missing.
    level : str
        Minimum log level: "DEBUG", "INFO", "WARNING", or "ERROR".
    max_mb : int
        Maximum size per log file (megabytes). Range: 1-1000.
        NOTE: Validated at input but reserved for future size-based rotation.
        Current implementation uses time-based rotation (midnight) only.
        This parameter ensures the config schema is locked for when
        size-based rotation is added without requiring a schema migration.
    retention_days : int
        Number of days to retain rotated log files. Range: 1-365.
    audit_db_path : Path | None
        Optional path to the audit SQLite database. When provided,
        the signal_audit table is created and the open connection returned.

    Returns
    -------
    sqlite3.Connection | None
        Open audit DB connection if audit_db_path was provided, else None.

    Raises
    ------
    ConfigurationError
        If parameters are out of range, log_dir cannot be created or
        is not writable, or if audit DB initialization fails.
    """
    # ─── Input validation (fail-fast) ────────────────────────────────────
    _valid_levels = ("DEBUG", "INFO", "WARNING", "ERROR")
    if level.upper() not in _valid_levels:
        raise ConfigurationError(f"Invalid log level '{level}'. Must be one of: {_valid_levels}")
    if not (_MAX_MB_LOWER <= max_mb <= _MAX_MB_UPPER):
        raise ConfigurationError(f"max_mb must be between {_MAX_MB_LOWER} and {_MAX_MB_UPPER}, got {max_mb}")
    if not (_RETENTION_DAYS_LOWER <= retention_days <= _RETENTION_DAYS_UPPER):
        raise ConfigurationError(
            f"retention_days must be between {_RETENTION_DAYS_LOWER} and {_RETENTION_DAYS_UPPER}, got {retention_days}"
        )

    # ─── Create log directory (fail-fast on permission error) ────────────
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError) as exc:
        raise ConfigurationError(f"Cannot create log directory '{log_dir}': {exc}") from exc

    # ─── Verify write access ─────────────────────────────────────────────
    pid = os.getpid()
    test_file = log_dir / f".write_test_{pid}"
    try:
        test_file.touch()
        test_file.unlink()
    except (PermissionError, OSError) as exc:
        raise ConfigurationError(f"Log directory '{log_dir}' exists but is not writable: {exc}") from exc

    # ─── Remove existing handlers (idempotent configuration) ─────────────
    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
        handler.close()

    # ─── Set root level ──────────────────────────────────────────────────
    root_logger.setLevel(getattr(logging, level.upper()))

    # ─── File handler: TimedRotatingFileHandler (midnight rotation) ──────
    formatter = StructuredJSONFormatter()
    file_handler = logging.handlers.TimedRotatingFileHandler(
        filename=log_dir / "system.jsonl",
        when="midnight",
        interval=1,
        backupCount=retention_days,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    # ─── Optional stderr handler for development ─────────────────────────
    if os.environ.get("DEV_MODE", "").lower() == "true":
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setFormatter(formatter)
        root_logger.addHandler(stderr_handler)

    # ─── Audit DB initialization ─────────────────────────────────────────
    audit_conn: sqlite3.Connection | None = None
    if audit_db_path is not None:
        audit_conn = _init_audit_db(audit_db_path)

    return audit_conn
