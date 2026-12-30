"""SQLite-backed metadata index for the Historical Data Downloader.

Tracks per-contract download state (last downloaded timestamp), data gaps,
and contract active/delisted status.  All SQL is parameterised — no f-string
interpolation anywhere.  WAL journal mode and NORMAL synchronous writes are
applied on every new connection for crash-resilience.

No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 — used at runtime (is_absolute(), str(db_path))
from typing import Any


__all__: list[str] = ["MetadataIndex", "currency_conflict"]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ISO 8601 UTC timestamp helpers — single responsibility, no magic literals.
# ---------------------------------------------------------------------------

_TS_FORMAT: str = "%Y-%m-%dT%H:%M:%S.%f+00:00"
"""Canonical ISO 8601 UTC format stored in every TEXT timestamp column."""


def _to_iso(dt: datetime) -> str:
    """Convert a datetime to the canonical ISO 8601 UTC string used in the DB.

    Args:
        dt: Any datetime.  If naive, it is assumed to already represent UTC.
            If timezone-aware with a non-UTC zone, it is converted to UTC
            before formatting.

    Returns:
        ISO 8601 string, e.g. ``"2024-03-15T16:00:00.000000+00:00"``.
    """
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        dt = dt.astimezone(UTC)
    return dt.strftime(_TS_FORMAT)


def _from_iso(value: str) -> datetime:
    """Parse an ISO 8601 UTC string back to a timezone-aware datetime (UTC).

    Args:
        value: String previously stored by :func:`_to_iso`.

    Returns:
        UTC-aware :class:`datetime`.

    Raises:
        ValueError: If *value* cannot be parsed.
    """
    return datetime.strptime(value, _TS_FORMAT).replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# DDL statements — applied once on connection creation.
# ---------------------------------------------------------------------------

_DDL_DOWNLOAD_STATE: str = """
CREATE TABLE IF NOT EXISTS download_state (
    symbol               TEXT NOT NULL,
    sec_type             TEXT NOT NULL,
    exchange             TEXT NOT NULL,
    currency             TEXT NOT NULL,
    bar_size             TEXT NOT NULL,
    first_downloaded_ts  TEXT,
    last_downloaded_ts   TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    PRIMARY KEY (symbol, sec_type, exchange, currency, bar_size)
);
"""

_DDL_MIGRATE_FIRST_DOWNLOADED: str = """
ALTER TABLE download_state ADD COLUMN first_downloaded_ts TEXT;
"""

_DDL_MIGRATE_SOURCE: str = """
ALTER TABLE download_state ADD COLUMN source TEXT DEFAULT 'ibkr';
"""

_DDL_MIGRATE_IMPORT_SOURCE_LABEL: str = """
ALTER TABLE download_state ADD COLUMN import_source_label TEXT;
"""

_DDL_MIGRATE_IMPORT_FILENAME: str = """
ALTER TABLE download_state ADD COLUMN import_filename TEXT;
"""

_DDL_DOWNLOAD_GAPS: str = """
CREATE TABLE IF NOT EXISTS download_gaps (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol           TEXT NOT NULL,
    sec_type         TEXT NOT NULL,
    exchange         TEXT NOT NULL,
    currency         TEXT NOT NULL,
    bar_size         TEXT NOT NULL,
    expected_start   TEXT NOT NULL,
    expected_end     TEXT NOT NULL,
    reason           TEXT NOT NULL,
    recorded_at      TEXT NOT NULL
);
"""

_DDL_DOWNLOAD_GAPS_IDX: str = """
CREATE INDEX IF NOT EXISTS idx_download_gaps_symbol
    ON download_gaps (symbol, sec_type, exchange, currency, bar_size);
"""

_DDL_CONTRACT_STATUS: str = """
CREATE TABLE IF NOT EXISTS contract_status (
    symbol        TEXT NOT NULL,
    sec_type      TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1,
    status_reason TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (symbol, sec_type)
);
"""

_DDL_TRADING_SCHEDULE: str = """
CREATE TABLE IF NOT EXISTS trading_schedule (
    symbol         TEXT NOT NULL,
    sec_type       TEXT NOT NULL,
    exchange       TEXT NOT NULL,
    currency       TEXT NOT NULL,
    trading_hours  TEXT,
    liquid_hours   TEXT,
    timezone_id    TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (symbol, sec_type, exchange, currency)
);
"""

_DDL_DATA_GAPS: str = """
CREATE TABLE IF NOT EXISTS data_gaps (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol              TEXT NOT NULL,
    sec_type            TEXT NOT NULL,
    bar_size            TEXT NOT NULL,
    expected_timestamp  TEXT NOT NULL,
    gap_type            TEXT NOT NULL,
    detected_at         TEXT NOT NULL,
    UNIQUE (symbol, sec_type, bar_size, expected_timestamp, gap_type)
);
"""

_DDL_DATA_GAPS_IDX: str = """
CREATE INDEX IF NOT EXISTS idx_data_gaps_contract
    ON data_gaps (symbol, sec_type, bar_size);
"""

# ---------------------------------------------------------------------------
# DML statements — parameterised with ``?``-placeholders throughout.
# ---------------------------------------------------------------------------

_SQL_GET_LAST_DOWNLOADED: str = """
SELECT last_downloaded_ts
FROM   download_state
WHERE  symbol   = ?
AND    sec_type = ?
AND    exchange = ?
AND    currency = ?
AND    bar_size = ?
LIMIT  1;
"""

_SQL_GET_FIRST_DOWNLOADED: str = """
SELECT first_downloaded_ts
FROM   download_state
WHERE  symbol   = ?
AND    sec_type = ?
AND    exchange = ?
AND    currency = ?
AND    bar_size = ?
LIMIT  1;
"""

_SQL_GET_DOWNLOAD_RANGE: str = """
SELECT first_downloaded_ts, last_downloaded_ts
FROM   download_state
WHERE  symbol   = ?
AND    sec_type = ?
AND    exchange = ?
AND    currency = ?
AND    bar_size = ?
LIMIT  1;
"""

_SQL_UPSERT_LAST_DOWNLOADED: str = """
INSERT INTO download_state
    (symbol, sec_type, exchange, currency, bar_size, last_downloaded_ts, updated_at)
VALUES
    (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, sec_type, exchange, currency, bar_size)
DO UPDATE SET
    last_downloaded_ts = excluded.last_downloaded_ts,
    updated_at         = excluded.updated_at;
"""

_SQL_UPSERT_FIRST_DOWNLOADED: str = """
UPDATE download_state
SET    first_downloaded_ts = ?,
       updated_at          = ?
WHERE  symbol   = ?
AND    sec_type = ?
AND    exchange = ?
AND    currency = ?
AND    bar_size = ?;
"""

_SQL_UPSERT_DOWNLOAD_RANGE: str = """
INSERT INTO download_state
    (symbol, sec_type, exchange, currency, bar_size,
     first_downloaded_ts, last_downloaded_ts, updated_at)
VALUES
    (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, sec_type, exchange, currency, bar_size)
DO UPDATE SET
    first_downloaded_ts = excluded.first_downloaded_ts,
    last_downloaded_ts  = excluded.last_downloaded_ts,
    updated_at          = excluded.updated_at;
"""

_SQL_UPSERT_IMPORT_METADATA: str = """
INSERT INTO download_state
    (symbol, sec_type, exchange, currency, bar_size,
     first_downloaded_ts, last_downloaded_ts, updated_at,
     source, import_source_label, import_filename)
VALUES
    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, sec_type, exchange, currency, bar_size)
DO UPDATE SET
    first_downloaded_ts = excluded.first_downloaded_ts,
    last_downloaded_ts  = excluded.last_downloaded_ts,
    updated_at          = excluded.updated_at,
    source              = excluded.source,
    import_source_label = excluded.import_source_label,
    import_filename     = excluded.import_filename;
"""

_SQL_GET_PROVENANCE: str = """
SELECT currency, source, import_source_label
FROM   download_state
WHERE  symbol   = ?
AND    sec_type = ?
AND    bar_size = ?
ORDER BY exchange, currency;
"""

_SQL_LIST_TRACKED_CONTRACTS: str = """
SELECT symbol, sec_type, exchange, currency, bar_size,
       first_downloaded_ts, last_downloaded_ts
FROM   download_state
ORDER BY symbol, sec_type, bar_size;
"""

_SQL_INSERT_GAP: str = """
INSERT INTO download_gaps
    (symbol, sec_type, exchange, currency, bar_size,
     expected_start, expected_end, reason, recorded_at)
VALUES
    (?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

_SQL_GET_ACTIVE_STATUS: str = """
SELECT active
FROM   contract_status
WHERE  symbol   = ?
AND    sec_type = ?
LIMIT  1;
"""

_SQL_UPSERT_CONTRACT_STATUS: str = """
INSERT INTO contract_status
    (symbol, sec_type, active, status_reason, updated_at)
VALUES
    (?, ?, ?, NULL, ?)
ON CONFLICT (symbol, sec_type)
DO UPDATE SET
    active        = excluded.active,
    status_reason = CASE
                        WHEN excluded.active = 0 THEN status_reason
                        ELSE NULL
                    END,
    updated_at    = excluded.updated_at;
"""

_SQL_UPDATE_STATUS_REASON: str = """
UPDATE contract_status
SET    status_reason = ?,
       updated_at    = ?
WHERE  symbol   = ?
AND    sec_type = ?;
"""

_SQL_UPSERT_TRADING_SCHEDULE: str = """
INSERT INTO trading_schedule
    (symbol, sec_type, exchange, currency, trading_hours, liquid_hours, timezone_id, updated_at)
VALUES
    (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, sec_type, exchange, currency)
DO UPDATE SET
    trading_hours = excluded.trading_hours,
    liquid_hours  = excluded.liquid_hours,
    timezone_id   = excluded.timezone_id,
    updated_at    = excluded.updated_at;
"""

_SQL_GET_TRADING_SCHEDULE: str = """
SELECT trading_hours, liquid_hours, timezone_id
FROM   trading_schedule
WHERE  symbol   = ?
AND    sec_type = ?
AND    exchange = ?
AND    currency = ?
LIMIT  1;
"""

_SQL_INSERT_DATA_GAP: str = """
INSERT OR IGNORE INTO data_gaps
    (symbol, sec_type, bar_size, expected_timestamp, gap_type, detected_at)
VALUES
    (?, ?, ?, ?, ?, ?);
"""

_SQL_GET_DATA_GAPS: str = """
SELECT *
FROM   data_gaps
WHERE  symbol   = ?
AND    sec_type = ?
AND    bar_size = ?
ORDER BY expected_timestamp ASC;
"""

_SQL_DELETE_DATA_GAPS: str = """
DELETE FROM data_gaps
WHERE  symbol   = ?
AND    sec_type = ?
AND    bar_size = ?;
"""

_SQL_DELETE_DOWNLOAD_STATE: str = """
DELETE FROM download_state
WHERE  symbol   = ?
AND    sec_type = ?
AND    exchange = ?
AND    currency = ?
AND    bar_size = ?;
"""

_SQL_DELETE_DOWNLOAD_GAPS_FOR_CONTRACT: str = """
DELETE FROM download_gaps
WHERE  symbol   = ?
AND    sec_type = ?
AND    exchange = ?
AND    currency = ?
AND    bar_size = ?;
"""

_VALID_GAP_TYPES: frozenset[str] = frozenset({"missing_bar", "missing_session"})


def currency_conflict(
    metadata: MetadataIndex, symbol: str, sec_type: str, bar_size: str, currency: str, *, has_bars: bool
) -> str | None:
    """Why bars in *currency* must not join what is stored of this ticker. ``None`` if they may.

    The stored file is named by the ticker alone, so bars of two currencies
    would end up in one price series. Bars without a record count as USD, as
    backtests read them.
    """
    stored = {code for code, _source, _label in metadata.get_provenance(symbol, sec_type, bar_size)}
    if not stored and has_bars:
        stored = {"USD"}
    others = sorted(stored - {currency})
    if not others:
        return None
    return (
        f"{symbol} already has {bar_size} bars in {' and '.join(others)}, and the new ones are in {currency}. "
        f"They are not mixed: delete the stored file of {symbol} and run `research.py reconcile-metadata` first"
    )


# ---------------------------------------------------------------------------
# MetadataIndex
# ---------------------------------------------------------------------------


class MetadataIndex:
    """SQLite-backed state tracker for the Historical Data Downloader.

    Maintains three tables:

    * ``download_state``   — last successfully downloaded timestamp per contract.
    * ``download_gaps``    — records of chunks skipped due to errors or missing data.
    * ``contract_status``  — active/delisted flag per (symbol, sec_type).

    All writes use parameterised statements.  No SQL is ever built by string
    interpolation, eliminating the injection surface entirely.

    The connection is opened in WAL mode (``PRAGMA journal_mode=WAL``) with
    ``PRAGMA synchronous=NORMAL`` so that a crash cannot corrupt the database
    while remaining fast enough for sequential bulk writes.

    Args:
        db_path: **Absolute** :class:`~pathlib.Path` to the SQLite file.  The
            parent directory must exist; the file is created on first access.

    Raises:
        ValueError: If *db_path* is a relative path.
        sqlite3.OperationalError: If the parent directory does not exist or is
            not writable.
    """

    def __init__(self, db_path: Path) -> None:
        if not db_path.is_absolute():
            raise ValueError(f"db_path must be an absolute Path, got relative: {db_path!r}")

        logger.debug(
            "Opening MetadataIndex at %s",
            db_path,
            extra={"domain": "[SYSTEM.DATA]"},
        )

        self._db_path: Path = db_path
        self._conn: sqlite3.Connection = sqlite3.connect(str(db_path))

        # Row factory enables column-name access (row["col"]) in SELECT results.
        self._conn.row_factory = sqlite3.Row

        # Performance / durability pragmas — applied before any schema work.
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")

        self._initialise_schema()

        logger.info(
            "MetadataIndex ready: %s",
            db_path,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _initialise_schema(self) -> None:
        """Create all tables and indexes if they do not already exist.

        Also performs forward-compatible migrations for columns added after
        the initial schema (e.g. ``first_downloaded_ts`` on ``download_state``).
        """
        self._conn.execute(_DDL_DOWNLOAD_STATE)
        self._conn.execute(_DDL_DOWNLOAD_GAPS)
        self._conn.execute(_DDL_DOWNLOAD_GAPS_IDX)
        self._conn.execute(_DDL_CONTRACT_STATUS)
        self._conn.execute(_DDL_TRADING_SCHEDULE)
        self._conn.execute(_DDL_DATA_GAPS)
        self._conn.execute(_DDL_DATA_GAPS_IDX)
        self._migrate_first_downloaded()
        self._migrate_provenance_columns()
        self._conn.commit()

    def _migrate_first_downloaded(self) -> None:
        """Add ``first_downloaded_ts`` column to ``download_state`` if missing.

        Handles the case where the database was created before this column
        existed.  ``ALTER TABLE ... ADD COLUMN`` is a no-op check via
        PRAGMA table_info — if the column already exists, this is skipped.
        """
        cursor = self._conn.execute("PRAGMA table_info(download_state);")
        columns = {row["name"] for row in cursor.fetchall()}
        if "first_downloaded_ts" not in columns:
            self._conn.execute(_DDL_MIGRATE_FIRST_DOWNLOADED)
            logger.info(
                "MetadataIndex migration: added first_downloaded_ts column to download_state",
                extra={"domain": "[SYSTEM.DATA]"},
            )

    def _migrate_provenance_columns(self) -> None:
        """Add provenance columns to ``download_state`` if missing.

        Three columns are migrated independently — if one exists and another
        does not, only the missing one is added.  Existing rows retain
        defaults: ``source='ibkr'``, ``import_source_label=NULL``,
        ``import_filename=NULL``.
        """
        cursor = self._conn.execute("PRAGMA table_info(download_state);")
        columns = {row["name"] for row in cursor.fetchall()}

        if "source" not in columns:
            self._conn.execute(_DDL_MIGRATE_SOURCE)
            logger.info(
                "MetadataIndex migration: added source column to download_state",
                extra={"domain": "[SYSTEM.DATA]"},
            )
        if "import_source_label" not in columns:
            self._conn.execute(_DDL_MIGRATE_IMPORT_SOURCE_LABEL)
            logger.info(
                "MetadataIndex migration: added import_source_label column to download_state",
                extra={"domain": "[SYSTEM.DATA]"},
            )
        if "import_filename" not in columns:
            self._conn.execute(_DDL_MIGRATE_IMPORT_FILENAME)
            logger.info(
                "MetadataIndex migration: added import_filename column to download_state",
                extra={"domain": "[SYSTEM.DATA]"},
            )

    # ------------------------------------------------------------------
    # Download-state API
    # ------------------------------------------------------------------

    def get_last_downloaded(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
    ) -> datetime | None:
        """Return the last successfully downloaded timestamp for a contract.

        Args:
            symbol:    Ticker symbol (e.g. ``"AAPL"``).
            sec_type:  Asset class (``"STK"``, ``"OPT"``, ``"FUT"``).
            exchange:  IBKR exchange string (e.g. ``"SMART"``).
            currency:  ISO 4217 currency code (e.g. ``"USD"``).
            bar_size:  IBKR bar size string (e.g. ``"1 day"``).

        Returns:
            UTC-aware :class:`datetime` of the last downloaded bar, or
            ``None`` if no record exists for this contract key.
        """
        cursor = self._conn.execute(
            _SQL_GET_LAST_DOWNLOADED,
            (symbol, sec_type, exchange, currency, bar_size),
        )
        row = cursor.fetchone()
        if row is None:
            return None

        ts_str: str = row["last_downloaded_ts"]
        result = _from_iso(ts_str)
        logger.debug(
            "get_last_downloaded: %s/%s/%s/%s/%s → %s",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            result.isoformat(),
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return result

    def update_last_downloaded(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        timestamp: datetime,
    ) -> None:
        """UPSERT the last downloaded timestamp for a contract.

        Inserts a new row or updates the existing one (identified by the
        composite primary key) in a single atomic statement.

        Args:
            symbol:    Ticker symbol.
            sec_type:  Asset class.
            exchange:  IBKR exchange string.
            currency:  ISO 4217 currency code.
            bar_size:  IBKR bar size string.
            timestamp: The latest bar timestamp to record.  Will be stored as
                an ISO 8601 UTC string.
        """
        now_iso: str = _to_iso(datetime.now(tz=UTC))
        ts_iso: str = _to_iso(timestamp)

        self._conn.execute(
            _SQL_UPSERT_LAST_DOWNLOADED,
            (symbol, sec_type, exchange, currency, bar_size, ts_iso, now_iso),
        )
        self._conn.commit()

        logger.debug(
            "update_last_downloaded: %s/%s/%s/%s/%s → %s",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            ts_iso,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def get_first_downloaded(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
    ) -> datetime | None:
        """Return the earliest successfully downloaded timestamp for a contract.

        Args:
            symbol:    Ticker symbol (e.g. ``"AAPL"``).
            sec_type:  Asset class (``"STK"``, ``"OPT"``, ``"FUT"``).
            exchange:  IBKR exchange string (e.g. ``"SMART"``).
            currency:  ISO 4217 currency code (e.g. ``"USD"``).
            bar_size:  IBKR bar size string (e.g. ``"1 day"``).

        Returns:
            UTC-aware :class:`datetime` of the first downloaded bar, or
            ``None`` if no record exists or the field has not been set.
        """
        cursor = self._conn.execute(
            _SQL_GET_FIRST_DOWNLOADED,
            (symbol, sec_type, exchange, currency, bar_size),
        )
        row = cursor.fetchone()
        if row is None:
            return None

        ts_str: str | None = row["first_downloaded_ts"]
        if ts_str is None:
            return None

        result = _from_iso(ts_str)
        logger.debug(
            "get_first_downloaded: %s/%s/%s/%s/%s → %s",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            result.isoformat(),
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return result

    def get_download_range(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
    ) -> tuple[datetime | None, datetime | None]:
        """Return the ``(first_downloaded_ts, last_downloaded_ts)`` for a contract.

        Args:
            symbol:    Ticker symbol.
            sec_type:  Asset class.
            exchange:  IBKR exchange string.
            currency:  ISO 4217 currency code.
            bar_size:  IBKR bar size string.

        Returns:
            ``(first, last)`` tuple of UTC-aware datetimes.  Either or both
            may be ``None`` if no record exists or the first_downloaded_ts
            has not been populated yet.
        """
        cursor = self._conn.execute(
            _SQL_GET_DOWNLOAD_RANGE,
            (symbol, sec_type, exchange, currency, bar_size),
        )
        row = cursor.fetchone()
        if row is None:
            return None, None

        first_str: str | None = row["first_downloaded_ts"]
        last_str: str = row["last_downloaded_ts"]

        first_ts = _from_iso(first_str) if first_str is not None else None
        last_ts = _from_iso(last_str)

        logger.debug(
            "get_download_range: %s/%s/%s/%s/%s → [%s, %s]",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            first_ts.isoformat() if first_ts else "None",
            last_ts.isoformat(),
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return first_ts, last_ts

    def update_download_range(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        first_timestamp: datetime,
        last_timestamp: datetime,
    ) -> None:
        """UPSERT both first and last downloaded timestamps atomically.

        Used when a download covers both backward and forward segments so
        both boundaries are updated in a single commit.

        Args:
            symbol:          Ticker symbol.
            sec_type:        Asset class.
            exchange:        IBKR exchange string.
            currency:        ISO 4217 currency code.
            bar_size:        IBKR bar size string.
            first_timestamp: Earliest bar timestamp to record.
            last_timestamp:  Latest bar timestamp to record.
        """
        now_iso: str = _to_iso(datetime.now(tz=UTC))
        first_iso: str = _to_iso(first_timestamp)
        last_iso: str = _to_iso(last_timestamp)

        self._conn.execute(
            _SQL_UPSERT_DOWNLOAD_RANGE,
            (symbol, sec_type, exchange, currency, bar_size, first_iso, last_iso, now_iso),
        )
        self._conn.commit()

        logger.debug(
            "update_download_range: %s/%s/%s/%s/%s → [%s, %s]",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            first_iso,
            last_iso,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    # ------------------------------------------------------------------
    # Import provenance
    # ------------------------------------------------------------------

    def upsert_import_metadata(  # noqa: PLR0913 — 1:1 mapping to 10-column SQL UPSERT
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        first_timestamp: datetime,
        last_timestamp: datetime,
        source: str,
        import_source_label: str | None,
        import_filename: str | None,
    ) -> None:
        """UPSERT ``download_state`` with full provenance metadata for user imports.

        Handles both INSERT (new key) and UPDATE (existing key) atomically.
        Existing ``update_last_downloaded()`` and ``update_download_range()``
        remain untouched — this method is additive.

        Args:
            symbol:              Ticker symbol.
            sec_type:            Asset class.
            exchange:            IBKR exchange string.
            currency:            ISO 4217 currency code.
            bar_size:            IBKR bar size string.
            first_timestamp:     Earliest bar timestamp.
            last_timestamp:      Latest bar timestamp.
            source:              Data origin identifier (``'ibkr'`` or
                                 ``'user_import'``).
            import_source_label: Optional user-provided label (e.g.
                                 ``'yahoo_finance'``).
            import_filename:     Original filename that was imported.
        """
        now_iso: str = _to_iso(datetime.now(tz=UTC))
        first_iso: str = _to_iso(first_timestamp)
        last_iso: str = _to_iso(last_timestamp)

        self._conn.execute(
            _SQL_UPSERT_IMPORT_METADATA,
            (
                symbol,
                sec_type,
                exchange,
                currency,
                bar_size,
                first_iso,
                last_iso,
                now_iso,
                source,
                import_source_label,
                import_filename,
            ),
        )
        self._conn.commit()

        logger.debug(
            "upsert_import_metadata: %s/%s/%s/%s/%s source=%s label=%s file=%s",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            source,
            import_source_label,
            import_filename,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def get_provenance(self, symbol: str, sec_type: str, bar_size: str) -> list[tuple[str, str, str | None]]:
        """Currency, source and import label of each download record of these bars."""
        rows = self._conn.execute(_SQL_GET_PROVENANCE, (symbol, sec_type, bar_size)).fetchall()
        return [(row["currency"], row["source"], row["import_source_label"]) for row in rows]

    def list_tracked_contracts(self) -> list[dict[str, Any]]:
        """Return all contracts with download state records.

        Each entry contains: ``symbol``, ``sec_type``, ``exchange``,
        ``currency``, ``bar_size``, ``first_downloaded_ts``, and
        ``last_downloaded_ts``.

        Returns:
            List of dicts, one per tracked contract key.  Timestamp fields
            are returned as UTC-aware :class:`datetime` objects (or ``None``
            for ``first_downloaded_ts`` if not yet populated).
        """
        cursor = self._conn.execute(_SQL_LIST_TRACKED_CONTRACTS)
        rows = cursor.fetchall()

        result: list[dict[str, Any]] = []
        for row in rows:
            first_str: str | None = row["first_downloaded_ts"]
            last_str: str = row["last_downloaded_ts"]
            result.append(
                {
                    "symbol": row["symbol"],
                    "sec_type": row["sec_type"],
                    "exchange": row["exchange"],
                    "currency": row["currency"],
                    "bar_size": row["bar_size"],
                    "first_downloaded_ts": _from_iso(first_str) if first_str else None,
                    "last_downloaded_ts": _from_iso(last_str),
                }
            )

        logger.debug(
            "list_tracked_contracts: %d contract(s) found",
            len(result),
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return result

    # ------------------------------------------------------------------
    # Gap recording API
    # ------------------------------------------------------------------

    def record_gap(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        expected_start: datetime,
        expected_end: datetime,
        reason: str,
    ) -> None:
        """Insert a gap record for a chunk that could not be downloaded.

        Gap records are consumed by Feature 2.3 (Data Normalizer) to identify
        holes in the historical archive.

        Args:
            symbol:         Ticker symbol.
            sec_type:       Asset class.
            exchange:       IBKR exchange string.
            currency:       ISO 4217 currency code.
            bar_size:       IBKR bar size string.
            expected_start: UTC start of the missing interval.
            expected_end:   UTC end of the missing interval.
            reason:         Human-readable reason enum string (e.g.
                            ``"pacing_exhausted"``, ``"no_data"``,
                            ``"server_error"``, ``"network_error"``).
        """
        now_iso: str = _to_iso(datetime.now(tz=UTC))
        start_iso: str = _to_iso(expected_start)
        end_iso: str = _to_iso(expected_end)

        self._conn.execute(
            _SQL_INSERT_GAP,
            (
                symbol,
                sec_type,
                exchange,
                currency,
                bar_size,
                start_iso,
                end_iso,
                reason,
                now_iso,
            ),
        )
        self._conn.commit()

        logger.info(
            "Gap recorded: %s/%s/%s/%s/%s [%s → %s] reason=%r",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            start_iso,
            end_iso,
            reason,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    # ------------------------------------------------------------------
    # Contract status API
    # ------------------------------------------------------------------

    def get_active_status(self, symbol: str, sec_type: str) -> bool:
        """Return whether a contract is currently considered active.

        If no record exists for this (symbol, sec_type) pair the contract is
        implicitly treated as active and ``True`` is returned — absent evidence
        of a problem, assume the contract is healthy.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset class.

        Returns:
            ``True`` if active (or unknown), ``False`` if delisted/unsubscribed.
        """
        cursor = self._conn.execute(
            _SQL_GET_ACTIVE_STATUS,
            (symbol, sec_type),
        )
        row = cursor.fetchone()
        if row is None:
            # No record → implicitly active.
            return True

        active: bool = bool(row["active"])
        logger.debug(
            "get_active_status: %s/%s → %s",
            symbol,
            sec_type,
            active,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return active

    def set_active_status(
        self,
        symbol: str,
        sec_type: str,
        active: bool,
        status_reason: str | None = None,
    ) -> None:
        """UPSERT the active flag for a contract.

        When *active* is ``False`` a *status_reason* should be provided to
        record why the contract was marked inactive (e.g.
        ``"subscription_missing"`` or ``"delisted"``).

        Args:
            symbol:        Ticker symbol.
            sec_type:      Asset class.
            active:        ``True`` = active, ``False`` = inactive.
            status_reason: Optional reason string, stored only when *active*
                           is ``False``.
        """
        now_iso: str = _to_iso(datetime.now(tz=UTC))
        active_int: int = 1 if active else 0

        self._conn.execute(
            _SQL_UPSERT_CONTRACT_STATUS,
            (symbol, sec_type, active_int, now_iso),
        )

        # Persist the reason separately so the UPSERT logic stays clean.
        if not active and status_reason is not None:
            self._conn.execute(
                _SQL_UPDATE_STATUS_REASON,
                (status_reason, now_iso, symbol, sec_type),
            )

        self._conn.commit()

        logger.info(
            "set_active_status: %s/%s → active=%s reason=%r",
            symbol,
            sec_type,
            active,
            status_reason,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    # ------------------------------------------------------------------
    # Trading schedule API
    # ------------------------------------------------------------------

    def upsert_trading_schedule(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        trading_hours: str | None,
        liquid_hours: str | None,
        timezone_id: str,
    ) -> None:
        """UPSERT trading schedule for a contract.

        Uses ON CONFLICT ... DO UPDATE for atomic overwrite.
        Stores timezone_id alongside hours strings for parser use.

        When *trading_hours* or *liquid_hours* is None or empty, the value
        is stored as SQL NULL and a WARNING is logged identifying the
        contract and the missing field.

        Args:
            symbol:        Ticker symbol (e.g. ``"AAPL"``).
            sec_type:      Asset class (``"STK"``, ``"OPT"``, ``"FUT"``).
            exchange:      IBKR exchange string (e.g. ``"SMART"``).
            currency:      ISO 4217 currency code (e.g. ``"USD"``).
            trading_hours: IBKR tradingHours string, or None/empty.
            liquid_hours:  IBKR liquidHours string, or None/empty.
            timezone_id:   IANA timezone identifier (e.g. ``"US/Eastern"``).
        """
        now_iso: str = _to_iso(datetime.now(tz=UTC))

        # Normalise empty strings to None (stored as SQL NULL).
        effective_trading_hours: str | None = trading_hours if trading_hours else None
        effective_liquid_hours: str | None = liquid_hours if liquid_hours else None

        if effective_trading_hours is None:
            logger.warning(
                "upsert_trading_schedule: trading_hours is None/empty for %s/%s/%s/%s — storing as NULL",
                symbol,
                sec_type,
                exchange,
                currency,
                extra={"domain": "[SYSTEM.DATA]"},
            )

        if effective_liquid_hours is None:
            logger.warning(
                "upsert_trading_schedule: liquid_hours is None/empty for %s/%s/%s/%s — storing as NULL",
                symbol,
                sec_type,
                exchange,
                currency,
                extra={"domain": "[SYSTEM.DATA]"},
            )

        self._conn.execute(
            _SQL_UPSERT_TRADING_SCHEDULE,
            (
                symbol,
                sec_type,
                exchange,
                currency,
                effective_trading_hours,
                effective_liquid_hours,
                timezone_id,
                now_iso,
            ),
        )
        self._conn.commit()

        logger.debug(
            "upsert_trading_schedule: %s/%s/%s/%s tz=%s",
            symbol,
            sec_type,
            exchange,
            currency,
            timezone_id,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def get_trading_schedule(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
    ) -> tuple[str, str, str] | None:
        """Retrieve stored trading schedule.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset class.
            exchange: IBKR exchange string.
            currency: ISO 4217 currency code.

        Returns:
            ``(trading_hours, liquid_hours, timezone_id)`` or ``None`` if
            no record exists for this contract key.
        """
        cursor = self._conn.execute(
            _SQL_GET_TRADING_SCHEDULE,
            (symbol, sec_type, exchange, currency),
        )
        row = cursor.fetchone()
        if row is None:
            return None

        return (row["trading_hours"], row["liquid_hours"], row["timezone_id"])

    # ------------------------------------------------------------------
    # Data gaps API
    # ------------------------------------------------------------------

    def record_data_gap(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
        expected_timestamp: datetime,
        gap_type: str,
    ) -> None:
        """Insert a single data gap record (idempotent via INSERT OR IGNORE).

        Does NOT auto-commit — the caller controls the transaction boundary.
        Use record_data_gaps_batch() for the typical normalizer flow where
        batch commit is needed.

        Parameters
        ----------
        symbol : str
            Ticker symbol.
        sec_type : str
            Security type (e.g., "STK", "FUT").
        bar_size : str
            IBKR bar size string (e.g., "5 mins", "1 day").
        expected_timestamp : datetime
            UTC timestamp of the expected but missing bar.
        gap_type : str
            One of: "missing_bar", "missing_session".

        Raises
        ------
        ValueError
            If gap_type is not in {"missing_bar", "missing_session"}.
        """
        if gap_type not in _VALID_GAP_TYPES:
            raise ValueError(f"Invalid gap_type {gap_type!r}. Must be one of: {sorted(_VALID_GAP_TYPES)}")

        ts_iso: str = _to_iso(expected_timestamp)
        now_iso: str = _to_iso(datetime.now(tz=UTC))

        self._conn.execute(
            _SQL_INSERT_DATA_GAP,
            (symbol, sec_type, bar_size, ts_iso, gap_type, now_iso),
        )

        logger.debug(
            "record_data_gap: %s/%s/%s ts=%s type=%s",
            symbol,
            sec_type,
            bar_size,
            ts_iso,
            gap_type,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def record_data_gaps_batch(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
        gaps: list[tuple[datetime, str]],
    ) -> None:
        """Insert multiple data gap records in a single transaction.

        Validates ALL gap_types upfront before any SQL execution.
        Executes INSERT OR IGNORE for each gap, then commits ONCE at the end.

        Parameters
        ----------
        symbol : str
            Ticker symbol.
        sec_type : str
            Security type.
        bar_size : str
            IBKR bar size string.
        gaps : list[tuple[datetime, str]]
            List of (expected_timestamp, gap_type) tuples to insert.

        Raises
        ------
        ValueError
            If ANY gap_type is not in {"missing_bar", "missing_session"}
            (checked for ALL entries before any SQL execution).
        """
        # Validate ALL gap_types upfront before any SQL.
        for _ts, gap_type in gaps:
            if gap_type not in _VALID_GAP_TYPES:
                raise ValueError(f"Invalid gap_type {gap_type!r}. Must be one of: {sorted(_VALID_GAP_TYPES)}")

        now_iso: str = _to_iso(datetime.now(tz=UTC))

        for expected_timestamp, gap_type in gaps:
            ts_iso: str = _to_iso(expected_timestamp)
            self._conn.execute(
                _SQL_INSERT_DATA_GAP,
                (symbol, sec_type, bar_size, ts_iso, gap_type, now_iso),
            )

        self._conn.commit()

        logger.info(
            "record_data_gaps_batch: %s/%s/%s — %d gaps inserted",
            symbol,
            sec_type,
            bar_size,
            len(gaps),
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def delete_data_gaps(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> None:
        """Delete all data_gaps records for the given contract.

        Commits immediately after deletion.
        """
        self._conn.execute(
            _SQL_DELETE_DATA_GAPS,
            (symbol, sec_type, bar_size),
        )
        self._conn.commit()

        logger.debug(
            "delete_data_gaps: %s/%s/%s",
            symbol,
            sec_type,
            bar_size,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def get_data_gaps(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> list[sqlite3.Row]:
        """Query data gaps for a contract, ordered by expected_timestamp ASC.

        Returns empty list if no gaps exist.
        """
        cursor = self._conn.execute(
            _SQL_GET_DATA_GAPS,
            (symbol, sec_type, bar_size),
        )
        return cursor.fetchall()

    # ------------------------------------------------------------------
    # Reconciliation API
    # ------------------------------------------------------------------

    def delete_download_state(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
    ) -> None:
        """Delete the download_state row for a single contract key.

        Used by metadata reconciliation to remove orphaned entries whose
        Parquet files no longer exist on disk.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset class.
            exchange: IBKR exchange string.
            currency: ISO 4217 currency code.
            bar_size: IBKR bar size string.
        """
        self._conn.execute(
            _SQL_DELETE_DOWNLOAD_STATE,
            (symbol, sec_type, exchange, currency, bar_size),
        )
        self._conn.commit()

        logger.info(
            "delete_download_state: removed %s/%s/%s/%s/%s",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def delete_download_gaps_for_contract(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
    ) -> None:
        """Delete all download_gaps rows for a single contract key.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset class.
            exchange: IBKR exchange string.
            currency: ISO 4217 currency code.
            bar_size: IBKR bar size string.
        """
        self._conn.execute(
            _SQL_DELETE_DOWNLOAD_GAPS_FOR_CONTRACT,
            (symbol, sec_type, exchange, currency, bar_size),
        )
        self._conn.commit()

        logger.debug(
            "delete_download_gaps_for_contract: removed gaps for %s/%s/%s/%s/%s",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    def purge_orphaned_contract(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
    ) -> None:
        """Remove all metadata for a contract across download_state, download_gaps, and data_gaps.

        Atomic: all three DELETEs execute within a single transaction.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset class.
            exchange: IBKR exchange string.
            currency: ISO 4217 currency code.
            bar_size: IBKR bar size string.
        """
        self._conn.execute(
            _SQL_DELETE_DOWNLOAD_STATE,
            (symbol, sec_type, exchange, currency, bar_size),
        )
        self._conn.execute(
            _SQL_DELETE_DOWNLOAD_GAPS_FOR_CONTRACT,
            (symbol, sec_type, exchange, currency, bar_size),
        )
        self._conn.execute(
            _SQL_DELETE_DATA_GAPS,
            (symbol, sec_type, bar_size),
        )
        self._conn.commit()

        logger.info(
            "purge_orphaned_contract: removed all metadata for %s/%s/%s/%s/%s",
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close the underlying SQLite connection.

        Safe to call multiple times — subsequent calls after the first are
        silently ignored.
        """
        try:
            self._conn.close()
            logger.debug(
                "MetadataIndex closed: %s",
                self._db_path,
                extra={"domain": "[SYSTEM.DATA]"},
            )
        except Exception as exc:  # Broad catch acceptable: lifecycle cleanup, not live trading path.
            # sqlite3 raises ProgrammingError when closing an already-closed
            # connection. Other drivers may raise OperationalError. Catching
            # Exception here ensures idempotent close() regardless of driver
            # internals — logged at DEBUG, never silenced.
            logger.debug(
                "MetadataIndex close() suppressed error (already closed): %s",
                exc,
                extra={"domain": "[SYSTEM.DATA]"},
            )
