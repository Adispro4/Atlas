"""Parquet read/write/append storage for the Historical Data Downloader.

Implements a single-file-per-(symbol, sec_type, bar_size) invariant:
every write either creates or replaces exactly one Parquet file in a
deterministic directory under ``{storage_root}/historical/{sec_type}/{symbol}/{bar_size}/``.

Filenames embed time-range metadata so downstream consumers can identify
coverage without opening the file:
    ``{symbol}_{barsize}_{YYYYMMDD_HHMMSS_start}_{YYYYMMDD_HHMMSS_end}.parquet``

Writes use an atomic temp-file → ``os.replace()`` pattern so no partial
file is ever visible to a concurrent reader, even on a crash.

Every read and every read-merge-replace holds a lock on the contract's folder,
so a download, an import and a trading run cannot lose each other's bars, and a
reader never blocks the replacement on Windows. ``locked()`` holds it for longer.

No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pandas as pd

from src.core.file_lock import FileLock, LockTimeoutError


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


__all__: list[str] = ["ParquetStore"]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical schema constants — single source of truth for all validation.
# ---------------------------------------------------------------------------

_CANONICAL_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
"""The five OHLCV data columns required in every stored DataFrame.

The timestamp is stored as the DatetimeIndex (UTC), not as a plain column.
"""

_OPTIONAL_COLUMNS: frozenset[str] = frozenset({"synthetic"})
"""Columns permitted alongside canonical OHLCV. ``synthetic`` (bool) marks
forward-filled placeholder bars inserted by the normalizer."""

_OHLCV_DTYPE: str = "float64"
"""Required dtype for every OHLCV column."""

_FILENAME_TS_FORMAT: str = "%Y%m%d_%H%M%S"
"""Timestamp format used inside Parquet filenames."""

_LOCK_NAME: str = ".lock"
_LOCK_TIMEOUT_SECONDS: float = 10.0
"""How long to wait for another process that uses the same contract's file. It needs it for a second at most."""


class _FolderLock:
    """The lock of one folder: between threads, and between processes. The same thread may take it again."""

    def __init__(self, folder: Path) -> None:
        self._threads = threading.RLock()
        self._processes = FileLock(folder / _LOCK_NAME)
        self._depth = 0

    @contextmanager
    def hold(self) -> Iterator[None]:
        if not self._threads.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
            raise self._timed_out()
        try:
            if self._depth == 0 and not self._processes.acquire(_LOCK_TIMEOUT_SECONDS):
                raise self._timed_out()
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    self._processes.release()
        finally:
            self._threads.release()

    def _timed_out(self) -> LockTimeoutError:
        return LockTimeoutError(
            f"{self._processes.path.parent} is still in use by another Atlas process after {_LOCK_TIMEOUT_SECONDS:g} s"
        )


_folder_locks: dict[Path, _FolderLock] = {}
_folder_locks_guard = threading.Lock()


def _folder_lock(folder: Path) -> _FolderLock:
    with _folder_locks_guard:
        return _folder_locks.setdefault(folder, _FolderLock(folder))


# ---------------------------------------------------------------------------
# ParquetStore
# ---------------------------------------------------------------------------


class ParquetStore:
    """Atomic Parquet read/write/append store for OHLCV historical data.

    Directory layout under *storage_root*::

        {storage_root}/{sec_type}/{symbol}/{bar_size}/
            {symbol}_{barsize}_{start}_{end}.parquet

    Exactly **one** Parquet file per ``(symbol, sec_type, bar_size)``
    combination is maintained at all times.  Appending new data merges,
    deduplicates (keeping the newer bar on collision), and atomically
    replaces the old file with a renamed version that reflects the new
    time range.

    Args:
        storage_root: **Absolute** :class:`~pathlib.Path` to the root data
            directory.  The ``historical/`` subtree is created on first write.

    Raises:
        ValueError: If *storage_root* is a relative path.
    """

    def __init__(self, storage_root: Path) -> None:
        if not storage_root.is_absolute():
            raise ValueError(f"storage_root must be an absolute Path, got relative: {storage_root!r}")
        self._root: Path = storage_root
        logger.debug(
            "ParquetStore initialised at %s",
            storage_root,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @contextmanager
    def locked(self, symbol: str, sec_type: str, bar_size: str) -> Iterator[None]:
        """Keep other processes and threads away from this contract's file during the block.

        For work that reads the bars, decides, and writes. ``read()`` and
        ``write()`` may be called inside it.

        Raises:
            LockTimeoutError: If another process keeps the file for 10 seconds.
        """
        with _folder_lock(self._resolve_dir(sec_type, symbol, bar_size)).hold():
            yield

    def write(
        self,
        df: pd.DataFrame,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> Path:
        """Write or append *df* to the single Parquet file for this contract.

        If no file exists yet, a new one is created.  If one already exists,
        its contents are merged with *df*, deduplicated by timestamp (newer
        data wins), sorted ascending, and the file is atomically replaced
        with an updated filename reflecting the new time range.

        Args:
            df:       DataFrame with a UTC ``DatetimeIndex`` named
                      ``"timestamp"`` (or unnamed) and the five canonical
                      OHLCV float64 columns.
            symbol:   Ticker symbol (e.g. ``"AAPL"``).
            sec_type: Asset-class string (e.g. ``"STK"``).
            bar_size: IBKR bar size string (e.g. ``"5 mins"``).

        Returns:
            :class:`~pathlib.Path` to the written Parquet file.

        Raises:
            ValueError: If *df* does not conform to the canonical schema.
            OSError:    If the directory cannot be created or the file cannot
                        be written (propagated immediately — no silent swallow).
            LockTimeoutError: If another process keeps the file for 10 seconds.
        """
        self._validate_schema(df)

        target_dir = self._resolve_dir(sec_type, symbol, bar_size)
        target_dir.mkdir(parents=True, exist_ok=True)

        with self.locked(symbol, sec_type, bar_size):
            existing_path = self._find_existing_file(target_dir, symbol, bar_size)

            if existing_path is not None:
                existing_df = pd.read_parquet(existing_path)
                merged_df = self._merge(existing_df, df)
            else:
                merged_df = df.sort_index()

            filename = self._build_filename(symbol, bar_size, merged_df)
            final_path = target_dir / filename
            tmp_path = self._temp_path(final_path)

            merged_df.to_parquet(tmp_path, compression="snappy", index=True)
            os.replace(tmp_path, final_path)

            # Remove the old file only after the new one is fully in place.
            if existing_path is not None and existing_path != final_path:
                existing_path.unlink(missing_ok=True)

        logger.info(
            "ParquetStore.write: %s/%s/%s → %s (%d rows)",
            sec_type,
            symbol,
            bar_size,
            final_path.name,
            len(merged_df),
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return final_path

    def read(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> pd.DataFrame | None:
        """Read the stored DataFrame for a contract, or ``None`` if absent.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset-class string.
            bar_size: IBKR bar size string.

        Returns:
            The stored :class:`~pandas.DataFrame`, or ``None`` if no Parquet
            file has been written yet for this contract.
        """
        target_dir = self._resolve_dir(sec_type, symbol, bar_size)
        df: pd.DataFrame | None = None
        if target_dir.is_dir():
            with self.locked(symbol, sec_type, bar_size):
                existing_path = self._find_existing_file(target_dir, symbol, bar_size)
                if existing_path is not None:
                    df = pd.read_parquet(existing_path)

        if df is None:
            logger.debug(
                "ParquetStore.read: no file found for %s/%s/%s",
                sec_type,
                symbol,
                bar_size,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return None

        logger.debug(
            "ParquetStore.read: loaded %s/%s/%s (%d rows)",
            sec_type,
            symbol,
            bar_size,
            len(df),
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return df

    def exists(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> bool:
        """Check whether a Parquet file exists for this contract without reading it.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset-class string.
            bar_size: IBKR bar size string.

        Returns:
            ``True`` if a Parquet file is present, ``False`` otherwise.
        """
        target_dir = self._resolve_dir(sec_type, symbol, bar_size)
        return self._find_existing_file(target_dir, symbol, bar_size) is not None

    def get_existing_range(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> tuple[datetime, datetime] | None:
        """Return the ``(min_timestamp, max_timestamp)`` of the stored file.

        Reads the full DataFrame to obtain the index extremes.  Returns
        ``None`` if no file exists.

        Args:
            symbol:   Ticker symbol.
            sec_type: Asset-class string.
            bar_size: IBKR bar size string.

        Returns:
            ``(first_bar_utc, last_bar_utc)`` tuple, or ``None``.
        """
        df = self.read(symbol, sec_type, bar_size)
        if df is None:
            return None

        first: datetime = df.index.min().to_pydatetime().replace(tzinfo=UTC)
        last: datetime = df.index.max().to_pydatetime().replace(tzinfo=UTC)
        return first, last

    def get_file_path(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> Path | None:
        """Return the path to the existing Parquet file for a contract, or ``None``.

        Exposes file location without leaking directory-resolution
        internals.  Useful for callers that need to manipulate the file
        directly (e.g. backup-before-overwrite).

        Args:
            symbol:   Ticker symbol (e.g. ``"AAPL"``).
            sec_type: Asset-class string (e.g. ``"STK"``).
            bar_size: IBKR bar size string (e.g. ``"5 mins"``).

        Returns:
            :class:`~pathlib.Path` to the Parquet file, or ``None`` if
            no file exists for this contract.
        """
        target_dir = self._resolve_dir(sec_type, symbol, bar_size)
        return self._find_existing_file(target_dir, symbol, bar_size)

    def get_storage_dir(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> Path:
        """Return the leaf directory path for a contract's Parquet storage.

        The directory may not exist yet — callers should create it if
        needed.  Layout:
        ``{root}/historical/{sec_type}/{symbol}/{compact_bar_size}/``

        Args:
            symbol:   Ticker symbol (e.g. ``"AAPL"``).
            sec_type: Asset-class string (e.g. ``"STK"``).
            bar_size: IBKR bar size string (e.g. ``"5 mins"``).

        Returns:
            :class:`~pathlib.Path` to the storage directory.
        """
        return self._resolve_dir(sec_type, symbol, bar_size)

    def list_symbols(self, sec_type: str, bar_size: str) -> list[str]:
        """Discover all symbols with data for a given security type and bar size.

        Scans directory structure under ``{root}/historical/{sec_type}/`` for
        symbol subdirectories that contain a ``{compact_bar_size}/`` folder
        with at least one Parquet file matching the expected naming pattern.

        Args:
            sec_type: Asset-class string (e.g. ``"STK"``, ``"OPT"``, ``"FUT"``).
            bar_size: IBKR bar size string (e.g. ``"1 day"``, ``"5 mins"``).

        Returns:
            Sorted list of unique symbol names with available data for the
            specified security type and bar size.  Returns an empty list if
            the sec_type directory does not exist or contains no matching data.
        """
        sec_type_dir = self._root / sec_type
        if not sec_type_dir.is_dir():
            logger.debug(
                "ParquetStore.list_symbols: sec_type directory does not exist: %s",
                sec_type_dir,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return []

        compact = self._compact_bar_size(bar_size)
        symbols: set[str] = set()

        for symbol_dir in sec_type_dir.iterdir():
            if not symbol_dir.is_dir():
                continue
            bar_size_dir = symbol_dir / compact
            if not bar_size_dir.is_dir():
                continue
            # Check for at least one Parquet file with the expected naming pattern
            pattern = f"{symbol_dir.name}_{compact}_*.parquet"
            if any(bar_size_dir.glob(pattern)):
                symbols.add(symbol_dir.name)

        result = sorted(symbols)
        logger.debug(
            "ParquetStore.list_symbols: found %d symbols for %s/%s",
            len(result),
            sec_type,
            bar_size,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return result

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _resolve_dir(self, sec_type: str, symbol: str, bar_size: str) -> Path:
        """Build the leaf directory path for a contract.

        Layout: ``{root}/{sec_type}/{symbol}/{compact_bar_size}/``
        """
        compact = self._compact_bar_size(bar_size)
        return self._root / sec_type / symbol / compact

    def _compact_bar_size(self, bar_size: str) -> str:
        """Strip spaces from a bar-size string for use in filesystem paths.

        Examples::

            "5 mins" → "5mins"
            "1 day"  → "1day"
            "1 hour" → "1hour"
        """
        return bar_size.replace(" ", "")

    def _build_filename(self, symbol: str, bar_size: str, df: pd.DataFrame) -> str:
        """Construct the canonical Parquet filename with embedded time range.

        Format: ``{symbol}_{barsize}_{YYYYMMDD_HHMMSS_start}_{YYYYMMDD_HHMMSS_end}.parquet``

        Args:
            symbol:   Ticker symbol.
            bar_size: IBKR bar size string (will be compacted).
            df:       DataFrame whose index supplies start/end timestamps.

        Returns:
            Filename string (no path component).
        """
        compact = self._compact_bar_size(bar_size)
        start_str = df.index.min().strftime(_FILENAME_TS_FORMAT)
        end_str = df.index.max().strftime(_FILENAME_TS_FORMAT)
        return f"{symbol}_{compact}_{start_str}_{end_str}.parquet"

    def _find_existing_file(self, directory: Path, symbol: str, bar_size: str) -> Path | None:
        """Return the single existing Parquet file for a contract, or ``None``.

        Uses a glob pattern anchored to the symbol and compacted bar size so
        it is immune to date-range changes in the filename.

        Args:
            directory: Leaf directory to search.
            symbol:    Ticker symbol.
            bar_size:  IBKR bar size string.

        Returns:
            Path to the first matching file, or ``None``.
        """
        if not directory.is_dir():
            return None

        compact = self._compact_bar_size(bar_size)
        pattern = f"{symbol}_{compact}_*.parquet"
        matches = sorted(directory.glob(pattern))
        if not matches:
            return None

        # Invariant: exactly one file should exist.  If there are somehow
        # multiple, log a warning and use the lexicographically last one
        # (most recent end-date in filename).
        if len(matches) > 1:
            logger.warning(
                "ParquetStore: found %d files matching %s in %s; expected exactly 1.  Using %s.",
                len(matches),
                pattern,
                directory,
                matches[-1].name,
                extra={"domain": "[SYSTEM.DATA]"},
            )
        return matches[-1]

    def _temp_path(self, final_path: Path) -> Path:
        """Return a sibling temp-file path for atomic write.

        The temp file lives in the same directory as *final_path* so that
        ``os.replace()`` is guaranteed to be a same-filesystem rename
        (zero-copy pointer swap).

        Args:
            final_path: The intended final path.

        Returns:
            ``Path`` with ``.tmp`` suffix appended to *final_path*.
        """
        return final_path.parent / (final_path.name + ".tmp")

    def _validate_schema(self, df: pd.DataFrame) -> None:
        """Assert *df* conforms to the canonical OHLCV schema.

        Checks:
        * The DataFrame contains at least one row.
        * The index is a ``DatetimeIndex`` with UTC timezone.
        * Exactly the five canonical columns exist (no extras, no missing).
        * Every canonical column has ``float64`` dtype.

        Args:
            df: DataFrame to validate.

        Raises:
            ValueError: With a descriptive message identifying the first
                violation encountered.
        """
        # --- row count check — must come first, before index operations ---
        if len(df) == 0:
            raise ValueError("DataFrame must contain at least one row; writing an empty DataFrame is forbidden")
        # --- index check ---
        if not isinstance(df.index, pd.DatetimeIndex):
            raise ValueError(f"DataFrame index must be a DatetimeIndex, got {type(df.index).__name__!r}")
        if df.index.tz is None:
            raise ValueError("DataFrame DatetimeIndex must be timezone-aware (UTC), got a naive (tz=None) index")
        if str(df.index.tz) not in {"UTC", "utc"}:
            raise ValueError(f"DataFrame DatetimeIndex timezone must be UTC, got {str(df.index.tz)!r}")

        # --- column presence check ---
        actual_cols: frozenset[str] = frozenset(df.columns)
        expected_cols: frozenset[str] = frozenset(_CANONICAL_COLUMNS)

        missing = expected_cols - actual_cols
        if missing:
            raise ValueError(f"DataFrame is missing canonical columns: {sorted(missing)}")

        extra = actual_cols - expected_cols - _OPTIONAL_COLUMNS
        if extra:
            raise ValueError(f"DataFrame contains unexpected columns: {sorted(extra)}")

        # --- synthetic column dtype check (if present) ---
        if "synthetic" in actual_cols:
            syn_dtype = str(df["synthetic"].dtype)
            if syn_dtype != "bool":
                raise ValueError(f"Column 'synthetic' must have dtype 'bool', got '{syn_dtype}'")

        # --- dtype check ---
        for col in _CANONICAL_COLUMNS:
            actual_dtype = str(df[col].dtype)
            if actual_dtype != _OHLCV_DTYPE:
                raise ValueError(f"Column {col!r} must have dtype {_OHLCV_DTYPE!r}, got {actual_dtype!r}")

    @staticmethod
    def _merge(existing: pd.DataFrame, incoming: pd.DataFrame) -> pd.DataFrame:
        """Merge two DataFrames, deduplicate by index, and sort ascending.

        For duplicate timestamps the *incoming* (newer) bar wins: the
        concatenation order ensures the last occurrence survives after
        ``keep="last"``.

        Args:
            existing: Previously stored DataFrame.
            incoming: New bars to incorporate.

        Returns:
            Merged, deduplicated, ascending-sorted DataFrame.
        """
        combined = pd.concat([existing, incoming])
        combined = combined[~combined.index.duplicated(keep="last")]
        return combined.sort_index()
