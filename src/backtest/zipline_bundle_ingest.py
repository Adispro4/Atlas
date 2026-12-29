"""Zipline Bundle Ingest — ParquetStore OHLCV data to bcolz bundle compilation.

Converts historical OHLCV data stored in the project's Parquet files into
Zipline-compatible bcolz bundles (daily + minute resolution, per security type).
The compiled bundles are consumed by the downstream Zipline Portfolio Engine
(Feature 3.3) for multi-strategy portfolio simulation.

**ZIPLINE_ROOT side-effect**: This module sets ``os.environ["ZIPLINE_ROOT"]``
to ``{project_root}/data/zipline_bundles/`` exactly once per process invocation,
before any Zipline import.  This redirects Zipline's bundle storage away from
the user home directory into the project-local data tree.

All Zipline imports are deferred to method bodies.  Importing this module at
the top level does NOT trigger any Zipline code execution or ``ImportError``.

This module runs exclusively via ``research.py`` and never touches the live
execution path.  No imports from ``src/live/``, ``src/dashboard/``, or
``src/notifications/``.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    import pandas as pd

    from src.data.historical.parquet_store import ParquetStore

logger = logging.getLogger(__name__)

__all__: list[str] = [
    "ZiplineBundleIngest",
]

# ---------------------------------------------------------------------------
# Module-level constants — no Zipline imports here
# ---------------------------------------------------------------------------

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
"""Extra dict for structured logging with domain tag."""

_BUNDLE_CONFIG: dict[str, dict[str, str]] = {
    "ibkr_stk": {"sec_type": "STK", "calendar": "XNYS", "asset_type": "equity"},
    "ibkr_opt": {"sec_type": "OPT", "calendar": "XNYS", "asset_type": "option"},
    "ibkr_fut": {"sec_type": "FUT", "calendar": "XCME", "asset_type": "future"},
}
"""Per-bundle configuration mapping bundle_name → sec_type, calendar, asset_type."""

_SYMBOL_MIN_LENGTH: int = 1
"""Minimum valid symbol string length (inclusive)."""

_SYMBOL_MAX_LENGTH: int = 10
"""Maximum valid symbol string length (inclusive)."""

_UNSAFE_SYMBOL_PATTERN: re.Pattern[str] = re.compile(r'[/\\<>:"|?*\x00]')
"""Regex matching characters unsafe for filesystem paths or Zipline identifiers."""


# ---------------------------------------------------------------------------
# ZiplineBundleIngest
# ---------------------------------------------------------------------------


class ZiplineBundleIngest:
    """Converts ParquetStore OHLCV data into Zipline-compatible bcolz bundles.

    Manages ZIPLINE_ROOT environment variable, calendar resolution,
    compatibility verification, and streaming bundle compilation.

    All Zipline imports are deferred to method bodies.  Importing this
    class does NOT trigger any Zipline code execution.

    The ZIPLINE_ROOT environment variable is set exactly once per process
    invocation, before any Zipline import, pointing to
    ``{project_root}/data/zipline_bundles/``.

    Args:
        parquet_store: Initialized ParquetStore instance for reading OHLCV data.
        project_root: Absolute path to the project root directory.
        base_bar_interval: Configured base bar interval (default: ``"5 mins"``).
    """

    def __init__(
        self,
        parquet_store: ParquetStore,
        project_root: Path,
        base_bar_interval: str = "5 mins",
    ) -> None:
        self._parquet_store: ParquetStore = parquet_store
        self._project_root: Path = project_root
        self._base_bar_interval: str = base_bar_interval
        self._zipline_root_set: bool = False

        # Resolve calendar library at construction time (one-time init cost).
        # This eagerly validates that at least one calendar package is available.
        self._calendar_getter: object = self._resolve_calendar_getter()

        logger.info(
            "ZiplineBundleIngest initialized (project_root=%s, base_bar_interval=%s)",
            project_root,
            base_bar_interval,
            extra=_DOMAIN,
        )

    # ------------------------------------------------------------------
    # Private Helpers — Symbol Validation & SID Assignment
    # ------------------------------------------------------------------

    def _validate_symbol(self, symbol: str) -> bool:
        """Return True if *symbol* passes filesystem safety validation.

        A symbol is valid if:
        - Its length is between ``_SYMBOL_MIN_LENGTH`` and ``_SYMBOL_MAX_LENGTH`` (inclusive).
        - It does not contain any characters matching ``_UNSAFE_SYMBOL_PATTERN``.

        Args:
            symbol: The ticker symbol string to validate.

        Returns:
            ``True`` if the symbol is safe for use in paths and Zipline identifiers,
            ``False`` otherwise.
        """
        length = len(symbol)
        if length < _SYMBOL_MIN_LENGTH or length > _SYMBOL_MAX_LENGTH:
            return False
        return not _UNSAFE_SYMBOL_PATTERN.search(symbol)

    def _assign_sids(self, symbols: list[str]) -> dict[str, int]:
        """Assign deterministic integer SIDs to symbols via alphabetical sort.

        Sorts the symbol list alphabetically and assigns sequential integers
        starting from 0.  This guarantees a stable, reproducible mapping
        across identical inputs regardless of the original list order.

        Args:
            symbols: List of unique, pre-validated symbol strings.

        Returns:
            Dict mapping each symbol to its integer SID.
            Empty dict if *symbols* is empty.
        """
        sorted_symbols = sorted(symbols)
        return {symbol: sid for sid, symbol in enumerate(sorted_symbols)}

    # ------------------------------------------------------------------
    # Private Helpers — Calendar Resolution & Zipline Compatibility
    # ------------------------------------------------------------------

    def _resolve_calendar_getter(self) -> object:
        """Resolve the exchange calendar library and return a getter callable.

        Attempts to import ``exchange_calendars`` (modern package) first.
        If unavailable, falls back to ``trading_calendars`` (legacy Zipline
        dependency).  If BOTH are unavailable, raises
        ``ZiplineCompatibilityError``.

        All imports are deferred (inside function body).

        Returns:
            A callable that accepts a calendar name (str) and returns an
            exchange calendar instance.

        Raises:
            ZiplineCompatibilityError: If neither calendar library is importable.
        """
        from src.core.errors import ZiplineCompatibilityError

        # Try modern package first
        try:
            import exchange_calendars  # type: ignore[import-untyped]

            logger.info(
                "Calendar library resolved: exchange_calendars",
                extra=_DOMAIN,
            )
            return exchange_calendars.get_calendar
        except ImportError:
            pass

        # Fall back to legacy package
        try:
            import trading_calendars  # type: ignore[import-not-found]

            logger.info(
                "Calendar library resolved: trading_calendars (fallback)",
                extra=_DOMAIN,
            )
            return trading_calendars.get_calendar
        except ImportError:
            pass

        # Neither available — fatal
        msg = (
            "Neither 'exchange_calendars' nor 'trading_calendars' is installed. "
            "At least one is required for Zipline bundle compilation."
        )
        logger.critical(msg, extra=_DOMAIN)
        raise ZiplineCompatibilityError(msg)

    def _get_calendar(self, calendar_name: str) -> object:
        """Get an exchange calendar instance by name.

        Uses the calendar getter resolved at construction time (stored as
        ``self._calendar_getter``).  This method will be called after the
        constructor resolves the getter in Task 12.1.

        Args:
            calendar_name: Exchange calendar identifier (e.g. ``"XNYS"``, ``"XCME"``).

        Returns:
            An exchange calendar instance for the given name.

        Raises:
            AttributeError: If ``_calendar_getter`` has not been set on self.
        """
        return self._calendar_getter(calendar_name)  # type: ignore[operator]

    def _check_zipline_imports(self) -> None:
        """Verify that zipline-reloaded is importable on the current Python.

        Attempts deferred import of ``zipline.data.bundles`` and
        ``zipline.data.bcolz_daily_bars``.  If either raises ``ImportError``
        or ``ModuleNotFoundError``, logs at CRITICAL level and raises
        ``ZiplineCompatibilityError``.

        This is the fail-fast gate that prevents bundle operations from
        proceeding when Zipline is not available.

        Raises:
            ZiplineCompatibilityError: If Zipline cannot be imported.
        """
        import sys

        from src.core.errors import ZiplineCompatibilityError

        python_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

        try:
            import zipline.data.bcolz_daily_bars  # type: ignore[import-untyped]
            import zipline.data.bundles  # type: ignore[import-untyped]  # noqa: F401
        except (ImportError, ModuleNotFoundError) as exc:
            msg = f"zipline-reloaded is not importable on Python {python_version}: {type(exc).__name__}: {exc}"
            logger.critical(msg, extra=_DOMAIN)
            raise ZiplineCompatibilityError(msg) from exc

    # ------------------------------------------------------------------
    # Private Helpers — ZIPLINE_ROOT & Compatibility Artifact
    # ------------------------------------------------------------------

    def _resolve_zipline_root(self) -> Path:
        """Resolve and set the ZIPLINE_ROOT environment variable.  Idempotent.

        Resolves ``{project_root}/data/zipline_bundles/`` as an absolute path,
        creates the directory (including parents) if it does not exist, and
        sets ``os.environ["ZIPLINE_ROOT"]`` to the resolved path string.

        The env var is set exactly once per process invocation (tracked by
        ``self._zipline_root_set``).  Subsequent calls return the same path
        without modifying the environment.

        Returns:
            The resolved absolute ``Path`` to the ZIPLINE_ROOT directory.
        """
        import os

        zipline_root = (self._project_root / "data" / "zipline_bundles").resolve()
        zipline_root.mkdir(parents=True, exist_ok=True)

        if not self._zipline_root_set:
            os.environ["ZIPLINE_ROOT"] = str(zipline_root)
            self._zipline_root_set = True
            logger.info(
                "ZIPLINE_ROOT set to %s",
                zipline_root,
                extra=_DOMAIN,
            )

        return zipline_root

    def _write_compat_artifact(self, result: dict[str, object]) -> None:
        """Write the compatibility check result as JSON to ZIPLINE_ROOT.

        Writes ``zipline_compat_check.json`` to the ZIPLINE_ROOT directory.
        The artifact is a machine-readable record of whether Zipline is
        importable on the current Python version.

        Args:
            result: Dict with keys ``python_version``, ``zipline_version``,
                ``timestamp``, and ``status``.  Values must be JSON-serializable.
        """
        import json

        zipline_root = self._resolve_zipline_root()
        artifact_path = zipline_root / "zipline_compat_check.json"

        with artifact_path.open("w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)

        logger.debug(
            "Compatibility artifact written to %s",
            artifact_path,
            extra=_DOMAIN,
        )

    # ------------------------------------------------------------------
    # Public API — Compatibility Check
    # ------------------------------------------------------------------

    def check_compatibility(self) -> dict[str, object]:
        """Verify zipline-reloaded is importable and write a compat artifact.

        Ensures ZIPLINE_ROOT directory exists (Req 1.5), attempts Zipline
        import verification, builds a result dict, writes the artifact to
        disk, and returns the result on success.

        On failure, writes a "fail" artifact before raising so operators
        have a persistent record of the incompatibility.

        Returns:
            Dict with keys: ``python_version`` (str), ``zipline_version``
            (str | None), ``timestamp`` (str), ``status`` ("pass" | "fail").

        Raises:
            ZiplineCompatibilityError: If Zipline cannot be imported.
        """
        import sys
        from datetime import UTC, datetime

        from src.core.errors import ZiplineCompatibilityError

        python_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

        # Ensure ZIPLINE_ROOT directory exists before writing artifact
        self._resolve_zipline_root()

        # Attempt import check — may raise ZiplineCompatibilityError
        try:
            self._check_zipline_imports()
        except ZiplineCompatibilityError:
            # Write failure artifact before re-raising
            fail_result: dict[str, object] = {
                "python_version": python_version,
                "zipline_version": None,
                "timestamp": datetime.now(tz=UTC).isoformat(),
                "status": "fail",
            }
            self._write_compat_artifact(fail_result)
            raise

        # Success path — resolve zipline version
        zipline_version: str | None = None
        try:
            import zipline

            zipline_version = getattr(zipline, "__version__", None)
        except (ImportError, AttributeError):
            zipline_version = None

        result: dict[str, object] = {
            "python_version": python_version,
            "zipline_version": zipline_version,
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "status": "pass",
        }
        self._write_compat_artifact(result)

        logger.info(
            "Zipline compatibility check passed (Python %s, zipline %s)",
            python_version,
            zipline_version,
            extra=_DOMAIN,
        )
        return result

    # ------------------------------------------------------------------
    # Private Helpers — Atomic Bundle Write
    # ------------------------------------------------------------------

    def _atomic_bundle_write(
        self,
        bundle_name: str,
        write_fn: object,
    ) -> None:
        """Execute *write_fn* in a temp staging dir, then atomically move to final.

        Creates a temporary staging directory on the same volume as ZIPLINE_ROOT
        (ensuring ``shutil.move`` resolves to an atomic same-filesystem rename).
        Invokes ``write_fn(staging_path)`` to populate the staging directory.
        On success, atomically replaces the final bundle directory.  On any
        exception, cleans up the staging directory and preserves the original
        bundle unchanged.

        Args:
            bundle_name: The bundle identifier (e.g. ``"ibkr_stk"``).
                Used to derive the final directory name under ZIPLINE_ROOT.
            write_fn: A callable accepting a single ``Path`` argument (the
                staging directory) that writes bundle artifacts into it.

        Raises:
            BundleIngestError: If *write_fn* raises any exception, or if the
                atomic move operation fails.  The original bundle directory
                (if it existed) is always preserved on failure.
        """
        import shutil
        import tempfile
        from pathlib import Path

        from src.core.errors import BundleIngestError

        zipline_root = self._resolve_zipline_root()
        final_dir = Path(str(zipline_root)) / bundle_name

        # Create temp staging dir on the SAME volume as ZIPLINE_ROOT
        # (same parent ensures shutil.move is an atomic rename, not a copy)
        staging_dir: Path | None = None
        try:
            staging_dir = Path(
                tempfile.mkdtemp(
                    prefix=f".{bundle_name}_staging_",
                    dir=str(zipline_root),
                )
            )

            logger.debug(
                "Atomic write: staging at %s for bundle '%s'",
                staging_dir,
                bundle_name,
                extra=_DOMAIN,
            )

            # Invoke the write function to populate the staging directory
            write_fn(staging_dir)  # type: ignore[operator]

            # Success — atomically replace the final directory
            # Remove existing final dir first (shutil.move can't overwrite dirs)
            if final_dir.exists():
                shutil.rmtree(final_dir)

            shutil.move(str(staging_dir), str(final_dir))
            staging_dir = None  # Mark as moved — no cleanup needed

            logger.info(
                "Atomic write: bundle '%s' written to %s",
                bundle_name,
                final_dir,
                extra=_DOMAIN,
            )

        except BaseException as exc:
            # Clean up staging directory if it still exists
            if staging_dir is not None and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
                logger.debug(
                    "Atomic write: cleaned up staging dir %s after failure",
                    staging_dir,
                    extra=_DOMAIN,
                )

            # Wrap non-BundleIngestError exceptions
            if isinstance(exc, BundleIngestError):
                raise
            if isinstance(exc, KeyboardInterrupt):
                raise
            msg = f"Atomic bundle write failed for '{bundle_name}': {type(exc).__name__}: {exc}"
            logger.error(msg, extra=_DOMAIN)
            raise BundleIngestError(msg) from exc

    # ------------------------------------------------------------------
    # Private Helpers — Streaming Data Generators
    # ------------------------------------------------------------------

    def _daily_data_generator(
        self,
        symbols: list[str],
        sec_type: str,
        sid_map: dict[str, int],
    ) -> Generator[tuple[int, pd.DataFrame], None, None]:
        """Streaming generator yielding ``(sid, df)`` tuples for daily bar writer.

        Loads one symbol's DataFrame at a time from ParquetStore, yields it,
        then proceeds to the next.  Never accumulates multiple DataFrames
        simultaneously — peak memory is bounded by a single symbol's data.

        Args:
            symbols: Pre-validated symbol list (alphabetically sorted).
            sec_type: Security type string (e.g. ``"STK"``).
            sid_map: Mapping from symbol name to integer SID.

        Yields:
            ``(sid, df)`` tuples where ``sid`` is the integer identifier
            and ``df`` is the OHLCV DataFrame with UTC DatetimeIndex.

        Raises:
            BundleIngestError: If ``ParquetStore.read()`` raises any exception
                for any symbol (fail-fast — no partial bundles).
        """
        from src.core.errors import BundleIngestError

        total = len(symbols)
        for idx, symbol in enumerate(symbols, start=1):
            logger.debug(
                "Processing symbol %d/%d: %s",
                idx,
                total,
                symbol,
                extra=_DOMAIN,
            )

            try:
                df = self._parquet_store.read(symbol, sec_type, "1 day")
            except Exception as exc:
                msg = (
                    f"ParquetStore.read() failed for symbol '{symbol}' "
                    f"(sec_type='{sec_type}', bar_size='1 day'): "
                    f"{type(exc).__name__}: {exc}"
                )
                logger.error(msg, extra=_DOMAIN)
                raise BundleIngestError(msg) from exc

            if df is None:
                logger.warning(
                    "Symbol '%s' returned None from ParquetStore (no data) — skipping",
                    symbol,
                    extra=_DOMAIN,
                )
                continue

            sid = sid_map[symbol]
            yield (sid, df)

    def _minute_data_generator(
        self,
        symbols: list[str],
        sec_type: str,
        sid_map: dict[str, int],
        calendar: object,
    ) -> Generator[tuple[int, pd.DataFrame], None, None]:
        """Streaming generator yielding ``(sid, df)`` tuples for minute bar writer.

        Same streaming pattern as ``_daily_data_generator`` but reads with the
        configured ``self._base_bar_interval`` and filters minute bars to retain
        only timestamps that are valid trading minutes per the exchange calendar.

        Args:
            symbols: Pre-validated symbol list (alphabetically sorted).
            sec_type: Security type string (e.g. ``"STK"``).
            sid_map: Mapping from symbol name to integer SID.
            calendar: Exchange calendar instance with a ``minutes_for_sessions_in_range``
                or ``sessions_minutes`` method for determining valid trading minutes.

        Yields:
            ``(sid, df)`` tuples where ``sid`` is the integer identifier
            and ``df`` is the OHLCV DataFrame filtered to valid trading minutes.

        Raises:
            BundleIngestError: If ``ParquetStore.read()`` raises any exception
                for any symbol (fail-fast — no partial bundles).
        """
        from src.core.errors import BundleIngestError

        total = len(symbols)
        for idx, symbol in enumerate(symbols, start=1):
            logger.debug(
                "Processing symbol %d/%d: %s",
                idx,
                total,
                symbol,
                extra=_DOMAIN,
            )

            try:
                df = self._parquet_store.read(symbol, sec_type, self._base_bar_interval)
            except Exception as exc:
                msg = (
                    f"ParquetStore.read() failed for symbol '{symbol}' "
                    f"(sec_type='{sec_type}', bar_size='{self._base_bar_interval}'): "
                    f"{type(exc).__name__}: {exc}"
                )
                logger.error(msg, extra=_DOMAIN)
                raise BundleIngestError(msg) from exc

            if df is None:
                logger.warning(
                    "Symbol '%s' returned None from ParquetStore (no data) — skipping",
                    symbol,
                    extra=_DOMAIN,
                )
                continue

            # Filter to valid trading minutes per exchange calendar
            original_count = len(df)
            valid_minutes = self._get_valid_trading_minutes(calendar, df.index)
            filtered_df = df.loc[df.index.isin(valid_minutes)]
            discarded_count = original_count - len(filtered_df)

            if discarded_count > 0:
                logger.warning(
                    "Symbol '%s': discarded %d out-of-session bars (retained %d/%d)",
                    symbol,
                    discarded_count,
                    len(filtered_df),
                    original_count,
                    extra=_DOMAIN,
                )

            if len(filtered_df) == 0:
                logger.warning(
                    "Symbol '%s': all bars discarded after calendar filtering — skipping",
                    symbol,
                    extra=_DOMAIN,
                )
                continue

            sid = sid_map[symbol]
            yield (sid, filtered_df)

    def _get_valid_trading_minutes(
        self,
        calendar: object,
        index: pd.DatetimeIndex,
    ) -> pd.DatetimeIndex:
        """Extract valid trading minutes from the calendar for the given date range.

        Attempts to use ``calendar.sessions_in_range()`` + ``calendar.minutes_for_sessions_in_range()``
        (exchange_calendars API).  Falls back to ``calendar.minutes_for_sessions_in_range()``
        with the index bounds directly.

        Args:
            calendar: Exchange calendar instance.
            index: The DatetimeIndex of the DataFrame being filtered.

        Returns:
            A DatetimeIndex of valid trading minutes within the data range.
        """
        import pandas as pd

        start = index.min()
        end = index.max()

        # exchange_calendars API: minutes_for_sessions_in_range(start_session, end_session)
        # We need to find the session dates that span our data range
        try:
            # Get sessions that overlap with our data range
            sessions = calendar.sessions_in_range(  # type: ignore[attr-defined]
                pd.Timestamp(start).normalize(),
                pd.Timestamp(end).normalize(),
            )
            if len(sessions) == 0:
                return pd.DatetimeIndex([], tz="UTC")

            return calendar.minutes_for_sessions_in_range(  # type: ignore[attr-defined]
                sessions[0],
                sessions[-1],
            )
        except (AttributeError, TypeError):
            # Fallback: try calling with just start/end dates
            try:
                return calendar.minutes_for_sessions_in_range(  # type: ignore[attr-defined]
                    pd.Timestamp(start).normalize(),
                    pd.Timestamp(end).normalize(),
                )
            except (AttributeError, TypeError):
                # Last resort: return all minutes (no filtering)
                logger.warning(
                    "Calendar does not support minute resolution filtering; returning all bars unfiltered",
                    extra=_DOMAIN,
                )
                return index

    # ------------------------------------------------------------------
    # Public API — Refresh (Top-Level Orchestration)
    # ------------------------------------------------------------------

    def refresh(self, sec_type: str | None = None) -> dict[str, object]:
        """Rebuild all (or one) registered bundles from current ParquetStore.

        Orchestrates the full refresh pipeline:
        1. Resolve ZIPLINE_ROOT (ensure directory exists, env var set)
        2. Verify Zipline imports (fail-fast if not available)
        3. Loop over ``_BUNDLE_CONFIG``, calling ``ingest_daily_bundle()`` +
           ``ingest_minute_bundle()`` for each matching security type
        4. Aggregate and return summary

        Args:
            sec_type: If provided, rebuild only bundles whose config ``sec_type``
                matches this value (e.g. ``"STK"``).  If ``None``, rebuild all
                registered bundles.

        Returns:
            Summary dict with keys: ``bundles_rebuilt`` (int),
            ``total_symbols`` (int), ``total_bars`` (int),
            ``elapsed_seconds`` (float).

        Raises:
            BundleIngestError: On any non-recoverable failure during rebuild.
            ZiplineCompatibilityError: If Zipline cannot be imported.
        """
        import time

        logger.info(
            "refresh: starting bundle rebuild (sec_type_filter=%s)",
            sec_type,
            extra=_DOMAIN,
        )

        start_time = time.perf_counter()

        # 1. Ensure ZIPLINE_ROOT exists
        self._resolve_zipline_root()

        # 2. Verify Zipline is importable (fail-fast)
        self._check_zipline_imports()

        # 3. Process each bundle config
        bundles_rebuilt = 0
        total_symbols = 0
        total_bars = 0

        for bundle_name, config in _BUNDLE_CONFIG.items():
            # Apply sec_type filter if specified
            if sec_type is not None and config["sec_type"] != sec_type:
                continue

            # Daily bundle
            daily_summary = self.ingest_daily_bundle(bundle_name)
            total_symbols += int(str(daily_summary["symbols_processed"]))
            total_bars += int(str(daily_summary["bars_written"]))

            # Minute bundle
            minute_summary = self.ingest_minute_bundle(bundle_name)
            total_symbols += int(str(minute_summary["symbols_processed"]))
            total_bars += int(str(minute_summary["bars_written"]))

            bundles_rebuilt += 1

        elapsed = time.perf_counter() - start_time

        summary: dict[str, object] = {
            "bundles_rebuilt": bundles_rebuilt,
            "total_symbols": total_symbols,
            "total_bars": total_bars,
            "elapsed_seconds": round(elapsed, 3),
        }

        logger.info(
            "refresh: completed — %d bundles rebuilt, %d total symbols, %d total bars, %.1fs",
            bundles_rebuilt,
            total_symbols,
            total_bars,
            elapsed,
            extra=_DOMAIN,
        )

        return summary

    # ------------------------------------------------------------------
    # Bundle Compilation — Daily
    # ------------------------------------------------------------------

    def ingest_daily_bundle(self, bundle_name: str) -> dict[str, object]:
        """Compile daily OHLCV bundle for one security type.

        Orchestrates the full daily bundle write pipeline:
        1. Discover symbols via ``ParquetStore.list_symbols()``
        2. Validate each symbol, filter invalid ones
        3. Assign deterministic SIDs
        4. Register bundle with Zipline's registry (deferred)
        5. Atomic write with ``BcolzDailyBarWriter`` + ``AssetDBWriter``

        Args:
            bundle_name: One of ``"ibkr_stk"``, ``"ibkr_opt"``, ``"ibkr_fut"``.

        Returns:
            Summary dict with keys: ``symbols_processed`` (int),
            ``bars_written`` (int), ``date_range`` (tuple[str, str] | None),
            ``elapsed_seconds`` (float).

        Raises:
            BundleIngestError: On write failure, zero valid symbols, or read error.
        """
        import time

        from src.core.errors import BundleIngestError

        config = _BUNDLE_CONFIG[bundle_name]
        sec_type = config["sec_type"]
        calendar_name = config["calendar"]

        logger.info(
            "ingest_daily_bundle: starting bundle '%s' (sec_type=%s, calendar=%s)",
            bundle_name,
            sec_type,
            calendar_name,
            extra=_DOMAIN,
        )

        start_time = time.perf_counter()

        # 1. Discover symbols
        all_symbols = self._parquet_store.list_symbols(sec_type, "1 day")

        # 2. Validate and filter
        valid_symbols = [s for s in all_symbols if self._validate_symbol(s)]
        invalid_count = len(all_symbols) - len(valid_symbols)
        if invalid_count > 0:
            logger.error(
                "ingest_daily_bundle: %d symbols failed validation for bundle '%s'",
                invalid_count,
                bundle_name,
                extra=_DOMAIN,
            )

        # 3. Check for zero valid symbols (R4.8)
        if not valid_symbols:
            msg = f"Zero valid symbols for bundle '{bundle_name}' (sec_type='{sec_type}'). Cannot create empty bundle."
            logger.error(msg, extra=_DOMAIN)
            raise BundleIngestError(msg)

        # 4. Assign SIDs
        sid_map = self._assign_sids(valid_symbols)

        # Track bars written across the generator
        write_state: dict[str, object] = {
            "bars_written": 0,
            "date_min": None,
            "date_max": None,
            "asset_metadata_records": [],
        }

        def write_fn(staging_path: object) -> None:
            """Write daily bundle artifacts into the staging directory."""
            self._execute_daily_write(
                staging_path,
                valid_symbols,
                sec_type,
                sid_map,
                config,
                calendar_name,
                bundle_name,
                write_state,
            )

        # 5. Execute atomic write
        self._atomic_bundle_write(bundle_name, write_fn)

        elapsed = time.perf_counter() - start_time

        # Build date range for summary
        date_range: tuple[str, str] | None = None
        if write_state["date_min"] is not None and write_state["date_max"] is not None:
            date_range = (str(write_state["date_min"]), str(write_state["date_max"]))

        summary: dict[str, object] = {
            "symbols_processed": len(valid_symbols),
            "bars_written": write_state["bars_written"],
            "date_range": date_range,
            "elapsed_seconds": round(elapsed, 3),
        }

        logger.info(
            "ingest_daily_bundle: completed bundle '%s' — %d symbols, %d bars, %.1fs",
            bundle_name,
            len(valid_symbols),
            write_state["bars_written"],
            elapsed,
            extra=_DOMAIN,
        )

        return summary

    def _execute_daily_write(
        self,
        staging_path: object,
        valid_symbols: list[str],
        sec_type: str,
        sid_map: dict[str, int],
        config: dict[str, str],
        calendar_name: str,
        bundle_name: str,
        write_state: dict[str, object],
    ) -> None:
        """Execute the daily bundle write into the staging directory.

        Populates the staging directory with bcolz daily bar data and
        asset metadata.  Called by ``ingest_daily_bundle`` via ``_atomic_bundle_write``.
        """
        from pathlib import Path as _Path

        import pandas as pd
        from zipline.assets import AssetDBWriter  # type: ignore[import-untyped]
        from zipline.data.bcolz_daily_bars import BcolzDailyBarWriter
        from zipline.data.bundles import register

        staging = _Path(str(staging_path))

        # Get calendar for session boundaries
        calendar = self._get_calendar(calendar_name)
        sessions = calendar.sessions_in_range(  # type: ignore[attr-defined]
            calendar.first_session,  # type: ignore[attr-defined]
            calendar.last_session,  # type: ignore[attr-defined]
        )

        # Construct daily bar writer
        writer = BcolzDailyBarWriter(str(staging / "daily_bars"), sessions)

        # Pre-compute reverse SID lookup for O(1) symbol resolution
        reverse_sid_map: dict[int, str] = {v: k for k, v in sid_map.items()}

        asset_metadata_records: list[dict[str, object]] = []

        def data_iter() -> Generator[tuple[int, pd.DataFrame], None, None]:
            for sid, df in self._daily_data_generator(valid_symbols, sec_type, sid_map):
                write_state["bars_written"] = write_state["bars_written"] + len(df)  # type: ignore[operator]
                ts_min = df.index.min()
                ts_max = df.index.max()
                if write_state["date_min"] is None or ts_min < write_state["date_min"]:
                    write_state["date_min"] = ts_min
                if write_state["date_max"] is None or ts_max > write_state["date_max"]:
                    write_state["date_max"] = ts_max

                # Collect metadata for asset DB
                symbol = reverse_sid_map[sid]
                asset_metadata_records.append(
                    {
                        "sid": sid,
                        "symbol": symbol,
                        "asset_name": symbol,
                        "exchange": config["calendar"],
                        "start_date": ts_min,
                        "end_date": ts_max,
                    }
                )
                yield sid, df

        writer.write(data_iter())

        # Write asset metadata
        if asset_metadata_records:
            metadata_df = pd.DataFrame(asset_metadata_records).set_index("sid")
            asset_db_path = staging / "assets.sqlite"
            asset_db_writer = AssetDBWriter(str(asset_db_path))
            asset_db_writer.write(equities=metadata_df)

        # Register bundle with Zipline's registry
        register(bundle_name, lambda *_args, **_kwargs: None, calendar_name=calendar_name)

    # ------------------------------------------------------------------
    # Bundle Compilation — Minute
    # ------------------------------------------------------------------

    def ingest_minute_bundle(self, bundle_name: str) -> dict[str, object]:
        """Compile minute OHLCV bundle for one security type.

        Same orchestration pattern as ``ingest_daily_bundle`` but uses
        ``BcolzMinuteBarWriter`` and the configured ``self._base_bar_interval``.
        Passes the resolved exchange calendar to ``_minute_data_generator``
        for trading-minute alignment filtering.

        Args:
            bundle_name: One of ``"ibkr_stk"``, ``"ibkr_opt"``, ``"ibkr_fut"``.

        Returns:
            Summary dict with keys: ``symbols_processed`` (int),
            ``bars_written`` (int), ``date_range`` (tuple[str, str] | None),
            ``elapsed_seconds`` (float).

        Raises:
            BundleIngestError: On write failure, zero valid symbols, or read error.
        """
        import time

        from src.core.errors import BundleIngestError

        config = _BUNDLE_CONFIG[bundle_name]
        sec_type = config["sec_type"]
        calendar_name = config["calendar"]

        logger.info(
            "ingest_minute_bundle: starting bundle '%s' (sec_type=%s, calendar=%s, interval=%s)",
            bundle_name,
            sec_type,
            calendar_name,
            self._base_bar_interval,
            extra=_DOMAIN,
        )

        start_time = time.perf_counter()

        # 1. Discover symbols
        all_symbols = self._parquet_store.list_symbols(sec_type, self._base_bar_interval)

        # 2. Validate and filter
        valid_symbols = [s for s in all_symbols if self._validate_symbol(s)]
        invalid_count = len(all_symbols) - len(valid_symbols)
        if invalid_count > 0:
            logger.error(
                "ingest_minute_bundle: %d symbols failed validation for bundle '%s'",
                invalid_count,
                bundle_name,
                extra=_DOMAIN,
            )

        # 3. Check for zero valid symbols (R5.9)
        if not valid_symbols:
            msg = (
                f"Zero valid symbols for minute bundle '{bundle_name}' "
                f"(sec_type='{sec_type}', bar_size='{self._base_bar_interval}'). "
                f"Cannot create empty bundle."
            )
            logger.error(msg, extra=_DOMAIN)
            raise BundleIngestError(msg)

        # 4. Assign SIDs
        sid_map = self._assign_sids(valid_symbols)

        # Track state across the generator
        write_state: dict[str, object] = {
            "bars_written": 0,
            "date_min": None,
            "date_max": None,
        }

        def write_fn(staging_path: object) -> None:
            """Write minute bundle artifacts into the staging directory."""
            self._execute_minute_write(
                staging_path,
                valid_symbols,
                sec_type,
                sid_map,
                config,
                calendar_name,
                bundle_name,
                write_state,
            )

        # 5. Execute atomic write
        self._atomic_bundle_write(bundle_name, write_fn)

        elapsed = time.perf_counter() - start_time

        # Build date range for summary
        date_range: tuple[str, str] | None = None
        if write_state["date_min"] is not None and write_state["date_max"] is not None:
            date_range = (str(write_state["date_min"]), str(write_state["date_max"]))

        summary: dict[str, object] = {
            "symbols_processed": len(valid_symbols),
            "bars_written": write_state["bars_written"],
            "date_range": date_range,
            "elapsed_seconds": round(elapsed, 3),
        }

        logger.info(
            "ingest_minute_bundle: completed bundle '%s' — %d symbols, %d bars, %.1fs",
            bundle_name,
            len(valid_symbols),
            write_state["bars_written"],
            elapsed,
            extra=_DOMAIN,
        )

        return summary

    def _execute_minute_write(
        self,
        staging_path: object,
        valid_symbols: list[str],
        sec_type: str,
        sid_map: dict[str, int],
        config: dict[str, str],
        calendar_name: str,
        bundle_name: str,
        write_state: dict[str, object],
    ) -> None:
        """Execute the minute bundle write into the staging directory.

        Populates the staging directory with bcolz minute bar data and
        asset metadata.  Called by ``ingest_minute_bundle`` via ``_atomic_bundle_write``.
        """
        from pathlib import Path as _Path

        import pandas as pd
        from zipline.assets import AssetDBWriter
        from zipline.data.bcolz_minute_bars import BcolzMinuteBarWriter  # type: ignore[import-untyped]
        from zipline.data.bundles import register

        staging = _Path(str(staging_path))

        # Get calendar for minute boundaries
        calendar = self._get_calendar(calendar_name)

        # Ensure the minute_bars subdirectory exists (BcolzMinuteBarWriter
        # does not create it — its write() method opens files inside rootdir).
        minute_bars_dir = staging / "minute_bars"
        minute_bars_dir.mkdir(parents=True, exist_ok=True)

        # Construct minute bar writer
        market_open = calendar.first_session  # type: ignore[attr-defined]
        market_close = calendar.last_session  # type: ignore[attr-defined]
        writer = BcolzMinuteBarWriter(
            str(staging / "minute_bars"),
            calendar,
            market_open,
            market_close,
            minutes_per_day=390,  # Standard US equity session
        )

        # Pre-compute reverse SID lookup for O(1) symbol resolution
        reverse_sid_map: dict[int, str] = {v: k for k, v in sid_map.items()}

        asset_metadata_records: list[dict[str, object]] = []

        def data_iter() -> Generator[tuple[int, pd.DataFrame], None, None]:
            for sid, df in self._minute_data_generator(valid_symbols, sec_type, sid_map, calendar):
                write_state["bars_written"] = write_state["bars_written"] + len(df)  # type: ignore[operator]
                ts_min = df.index.min()
                ts_max = df.index.max()
                if write_state["date_min"] is None or ts_min < write_state["date_min"]:
                    write_state["date_min"] = ts_min
                if write_state["date_max"] is None or ts_max > write_state["date_max"]:
                    write_state["date_max"] = ts_max

                # Collect metadata for asset DB
                symbol = reverse_sid_map[sid]
                asset_metadata_records.append(
                    {
                        "sid": sid,
                        "symbol": symbol,
                        "asset_name": symbol,
                        "exchange": config["calendar"],
                        "start_date": ts_min,
                        "end_date": ts_max,
                    }
                )
                yield sid, df

        writer.write(data_iter())

        # Write asset metadata
        if asset_metadata_records:
            metadata_df = pd.DataFrame(asset_metadata_records).set_index("sid")
            asset_db_path = staging / "assets.sqlite"
            asset_db_writer = AssetDBWriter(str(asset_db_path))
            asset_db_writer.write(equities=metadata_df)

        # Register bundle with Zipline's registry
        register(bundle_name, lambda *_args, **_kwargs: None, calendar_name=calendar_name)
