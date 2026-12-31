"""Structured JSON logging, with one file for each process.

Provides the sole setup path for the logging network. No
logging.basicConfig() or print() permitted anywhere in the codebase.
"""

import json
import logging
import logging.handlers
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.core.errors import ConfigurationError
from src.core.file_lock import FileLock


__all__: list[str] = ["configure_logging"]

logger = logging.getLogger(__name__)

_MAX_MB_LOWER: int = 1
_MAX_MB_UPPER: int = 1000
_RETENTION_DAYS_LOWER: int = 1
_RETENTION_DAYS_UPPER: int = 365
_MAX_LOG_NAMES: int = 50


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


_LAST_OWNER_ENDS_SECONDS = 5.0
"""A process that is ending gives its other files back before its log, and a restart must not fail for that."""

_name_lock: FileLock | None = None
"""Keeps the log file of this process to itself."""


def _claim_log_name(log_dir: Path, name: str, *, shared_name: bool) -> str:
    """Reserve ``{name}.jsonl`` for this process and return the name it got.

    With *shared_name*, a process that finds the name taken uses ``{name}-2``,
    ``{name}-3`` and so on.
    """
    global _name_lock  # noqa: PLW0603 — logging is one per process
    if _name_lock is not None:
        _name_lock.release()
        _name_lock = None
    for number in range(1, _MAX_LOG_NAMES + 1 if shared_name else 2):
        candidate = name if number == 1 else f"{name}-{number}"
        lock = FileLock(log_dir / f".{candidate}.lock")
        if lock.acquire(0.0 if shared_name else _LAST_OWNER_ENDS_SECONDS):
            _name_lock = lock
            return candidate
    raise ConfigurationError(f"Another process writes to '{log_dir / name}.jsonl'. Is Atlas already running?")


def configure_logging(
    log_dir: Path,
    level: str,
    max_mb: int,
    retention_days: int,
    *,
    name: str,
    shared_name: bool = False,
) -> None:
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
    name : str
        Name of the log file without its ending, such as ``live_paper``. Each
        process has a file of its own: Windows cannot rename a file at
        midnight that another process has open.
    shared_name : bool
        Whether several processes may run under this name. The second one then
        writes to ``{name}-2.jsonl``. Otherwise it is refused.

    Raises
    ------
    ConfigurationError
        If parameters are out of range, log_dir cannot be created or
        is not writable, or if another process uses the log file.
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

    file_name = _claim_log_name(log_dir, name, shared_name=shared_name)

    # ─── Set root level ──────────────────────────────────────────────────
    root_logger.setLevel(getattr(logging, level.upper()))

    # ─── File handler: TimedRotatingFileHandler (midnight rotation) ──────
    formatter = StructuredJSONFormatter()
    file_handler = logging.handlers.TimedRotatingFileHandler(
        filename=log_dir / f"{file_name}.jsonl",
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
