"""Data normalization and structural gap detection for historical data.

Contains:
  - ``parse_trading_hours()`` — pure function that parses IBKR trading hours
    strings into sorted UTC session tuples (Task 1.7).
  - ``NormalizationResult`` — frozen dataclass capturing the outcome of a
    single normalization run (Task 3.1).
  - ``DataNormalizer`` — composition-based class that reads Parquet data,
    detects structural gaps, and inserts forward-fill placeholder bars to
    produce a contiguous DatetimeIndex (Tasks 3.1 - 3.7).

No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from __future__ import annotations

import logging
import zoneinfo
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pandas as pd

from src.core.const import BAR_PERIOD_SECONDS


if TYPE_CHECKING:
    from src.data.historical.metadata import MetadataIndex
    from src.data.historical.parquet_store import ParquetStore


__all__: list[str] = ["DataNormalizer", "NormalizationResult", "parse_trading_hours"]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants for time validation
# ---------------------------------------------------------------------------

_MAX_HOUR: int = 23
_MAX_MINUTE: int = 59
_DATE_STR_LEN: int = 8
_TIME_STR_LEN: int = 4


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _validate_inputs(trading_hours_str: str, timezone_id: str) -> bool:
    """Return True if both inputs are non-empty strings, False otherwise."""
    if not trading_hours_str or not isinstance(trading_hours_str, str) or not trading_hours_str.strip():
        logger.warning(
            "[SYSTEM.DATA] WARNING: empty/None trading_hours_str, timezone_id=%r",
            timezone_id,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return False

    if not timezone_id or not isinstance(timezone_id, str) or not timezone_id.strip():
        logger.warning(
            "[SYSTEM.DATA] WARNING: empty/None timezone_id, trading_hours_str=%r",
            trading_hours_str,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return False

    return True


def _resolve_timezone(timezone_id: str, trading_hours_str: str) -> zoneinfo.ZoneInfo | None:
    """Resolve timezone_id to a ZoneInfo instance, or None on failure."""
    try:
        return zoneinfo.ZoneInfo(timezone_id)
    except (KeyError, ValueError, OSError):
        logger.warning(
            "[SYSTEM.DATA] WARNING: invalid timezone_id=%r, trading_hours_str=%r",
            timezone_id,
            trading_hours_str,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return None


def _parse_date(date_str: str) -> tuple[int, int, int] | None:
    """Parse YYYYMMDD into (year, month, day) or None if invalid."""
    if len(date_str) != _DATE_STR_LEN:
        return None
    if not date_str.isdigit():
        return None
    year = int(date_str[0:4])
    month = int(date_str[4:6])
    day = int(date_str[6:8])
    # Validate by constructing a date
    datetime(year, month, day)  # noqa: DTZ001
    return (year, month, day)


def _parse_time_range(
    time_range_str: str,
    year: int,
    month: int,
    day: int,
    tz: zoneinfo.ZoneInfo,
) -> tuple[datetime, datetime] | None:
    """Parse a single 'HHMM-HHMM' range into a UTC (start, end) tuple.

    Returns None if the time range is malformed or has invalid values.
    """
    if "-" not in time_range_str:
        return None

    start_str, end_str = time_range_str.split("-", 1)

    if len(start_str) != _TIME_STR_LEN or len(end_str) != _TIME_STR_LEN:
        return None

    start_hour = int(start_str[0:2])
    start_minute = int(start_str[2:4])
    end_hour = int(end_str[0:2])
    end_minute = int(end_str[2:4])

    # Validate hour/minute ranges
    if not (0 <= start_hour <= _MAX_HOUR and 0 <= start_minute <= _MAX_MINUTE):
        return None
    if not (0 <= end_hour <= _MAX_HOUR and 0 <= end_minute <= _MAX_MINUTE):
        return None

    # Create local-aware start datetime
    start_local = datetime(year, month, day, start_hour, start_minute, tzinfo=tz)

    # Determine end datetime: overnight if end <= start
    end_time_minutes = end_hour * 60 + end_minute
    start_time_minutes = start_hour * 60 + start_minute

    if end_time_minutes <= start_time_minutes:
        # Overnight session: end is on the next calendar day
        next_day = datetime(year, month, day, tzinfo=tz) + timedelta(days=1)
        end_local = next_day.replace(hour=end_hour, minute=end_minute)
    else:
        end_local = datetime(year, month, day, end_hour, end_minute, tzinfo=tz)

    # Convert to UTC
    start_utc = start_local.astimezone(UTC)
    end_utc = end_local.astimezone(UTC)

    return (start_utc, end_utc)


def _parse_segment(
    segment: str,
    tz: zoneinfo.ZoneInfo,
    trading_hours_str: str,
    timezone_id: str,
) -> list[tuple[datetime, datetime]] | None:
    """Parse a single date segment into session tuples.

    Returns None to signal a malformed segment that should abort parsing.
    Returns an empty list for CLOSED segments.
    """
    stripped = segment.strip()
    if not stripped:
        return []

    parts = stripped.split(":", 1)
    if len(parts) != 2:  # noqa: PLR2004
        logger.warning(
            "[SYSTEM.DATA] WARNING: malformed segment %r in trading_hours_str=%r, timezone_id=%r",
            stripped,
            trading_hours_str,
            timezone_id,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return None

    date_str, ranges_str = parts

    # Handle CLOSED segments
    if ranges_str.strip().upper() == "CLOSED":
        return []

    # Parse date
    date_parts = _parse_date(date_str)
    if date_parts is None:
        logger.warning(
            "[SYSTEM.DATA] WARNING: invalid date %r in trading_hours_str=%r, timezone_id=%r",
            date_str,
            trading_hours_str,
            timezone_id,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return None

    year, month, day = date_parts

    # Parse time ranges
    results: list[tuple[datetime, datetime]] = []
    for raw_range in ranges_str.split(","):
        raw_range_stripped = raw_range.strip()
        if not raw_range_stripped:
            continue

        parsed = _parse_time_range(raw_range_stripped, year, month, day, tz)
        if parsed is None:
            logger.warning(
                "[SYSTEM.DATA] WARNING: malformed time range %r in trading_hours_str=%r, timezone_id=%r",
                raw_range_stripped,
                trading_hours_str,
                timezone_id,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return None

        results.append(parsed)

    return results


# ---------------------------------------------------------------------------
# Public API — parse_trading_hours
# ---------------------------------------------------------------------------


def parse_trading_hours(
    trading_hours_str: str,
    timezone_id: str,
) -> list[tuple[datetime, datetime]]:
    """Parse an IBKR trading hours string into sorted UTC session tuples.

    Input format (from IBKR ContractDetails.tradingHours):
        ``20090507:0700-1830,1830-2330;20090508:CLOSED;20090509:0700-1830``

    Format rules:
        - Semicolon-delimited date segments
        - Each segment: ``YYYYMMDD:`` followed by comma-delimited time ranges
          OR ``CLOSED``
        - Time ranges: ``HHMM-HHMM`` (local exchange time, 24-hour format)
        - Overnight sessions: end time <= start time means crosses midnight

    Parameters
    ----------
    trading_hours_str : str
        Raw IBKR trading hours string.
    timezone_id : str
        IANA timezone identifier (e.g., "US/Eastern", "US/Central").

    Returns
    -------
    list[tuple[datetime, datetime]]
        Sorted list of ``(start_utc, end_utc)`` tuples where both datetimes
        are UTC-aware and ``start_utc < end_utc``. Returns empty list on any
        malformed input or invalid timezone.
    """
    if not _validate_inputs(trading_hours_str, timezone_id):
        return []

    tz = _resolve_timezone(timezone_id, trading_hours_str)
    if tz is None:
        return []

    try:
        results: list[tuple[datetime, datetime]] = []

        for segment in trading_hours_str.split(";"):
            segment_results = _parse_segment(segment, tz, trading_hours_str, timezone_id)
            if segment_results is None:
                return []
            results.extend(segment_results)

        results.sort(key=lambda t: t[0])
        return results

    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        logger.warning(
            "[SYSTEM.DATA] WARNING: parse failure for trading_hours_str=%r, timezone_id=%r",
            trading_hours_str,
            timezone_id,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        return []


# ---------------------------------------------------------------------------
# Public API — NormalizationResult
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NormalizationResult:
    """Outcome of a single contract normalization run.

    Immutable value object returned by :meth:`DataNormalizer.normalize`.

    Attributes
    ----------
    success : bool
        ``True`` if normalization completed without error; ``False`` if an
        unrecoverable error prevented completion.
    gaps_detected : int
        Count of missing bar timestamps identified in the stored DataFrame
        relative to the expected trading-session schedule.
    placeholders_inserted : int
        Count of zero-volume forward-fill bars written to the Parquet store
        to close structural gaps.
    error_message : str | None
        Human-readable description of the failure when ``success=False``.
        ``None`` on success.
    """

    success: bool
    gaps_detected: int
    placeholders_inserted: int
    error_message: str | None = None


# ---------------------------------------------------------------------------
# Public API — DataNormalizer
# ---------------------------------------------------------------------------


class DataNormalizer:
    """Detects structural gaps and inserts forward-fill placeholder bars.

    Reads OHLCV data from a :class:`~src.data.historical.parquet_store.ParquetStore`,
    determines expected bar timestamps from the trading schedule stored in
    :class:`~src.data.historical.metadata.MetadataIndex`, and inserts
    zero-volume placeholder bars for every missing timestamp to produce a
    contiguous :class:`pandas.DatetimeIndex`.

    All operations are fully offline — no TWS connection is required.

    The class uses strict composition: both collaborators are injected via the
    constructor and stored as private attributes.  No global singletons.

    Parameters
    ----------
    store : ParquetStore
        Atomic Parquet read/write store.  Used to read existing data and to
        write the normalised DataFrame back to disk via atomic
        ``os.replace()`` swap.
    metadata : MetadataIndex
        SQLite metadata index.  Used to retrieve the per-contract trading
        schedule for session-boundary computation and to record detected
        structural data gaps in the ``data_gaps`` table.

    Example
    -------
    ::

        store    = ParquetStore(storage_root=Path("/data"))
        metadata = MetadataIndex(db_path=Path("/data/metadata.sqlite"))
        normalizer = DataNormalizer(store=store, metadata=metadata)
        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")
    """

    def __init__(self, store: ParquetStore, metadata: MetadataIndex) -> None:
        self._store: ParquetStore = store
        self._metadata: MetadataIndex = metadata

        logger.debug(
            "DataNormalizer initialised",
            extra={"domain": "[SYSTEM.DATA]"},
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def normalize(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> NormalizationResult:
        """Run gap detection (and later, placeholder insertion) for one contract.

        Reads the stored Parquet data, determines expected bar timestamps from
        the persisted trading schedule, identifies structural gaps, classifies
        them, and records the results in the ``data_gaps`` SQLite table.

        Parameters
        ----------
        symbol : str
            Ticker symbol (e.g., ``"AAPL"``).
        sec_type : str
            IBKR security type (e.g., ``"STK"``, ``"FUT"``, ``"OPT"``).
        exchange : str
            IBKR exchange string (e.g., ``"SMART"``, ``"GLOBEX"``).
        currency : str
            ISO 4217 currency code (e.g., ``"USD"``).
        bar_size : str
            IBKR bar size string (e.g., ``"5 mins"``, ``"1 day"``).
        start : datetime | None
            Optional start bound (inclusive) for normalization. If ``None``,
            uses the stored DataFrame's minimum timestamp.
        end : datetime | None
            Optional end bound (inclusive) for normalization. If ``None``,
            uses the stored DataFrame's maximum timestamp.

        Returns
        -------
        NormalizationResult
            Frozen dataclass with gap detection outcome.
        """
        # Locked from the read to the write, so bars stored meanwhile are not overwritten with older ones.
        with self._store.locked(symbol, sec_type, bar_size):
            return self._normalize_locked(symbol, sec_type, exchange, currency, bar_size, start=start, end=end)

    def _normalize_locked(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        *,
        start: datetime | None,
        end: datetime | None,
    ) -> NormalizationResult:
        # -- Step 1: Read stored data ----------------------------------------
        df = self._store.read(symbol, sec_type, bar_size)
        if df is None or df.empty:
            logger.debug(
                "normalize: no stored data for %s/%s/%s — skipping",
                symbol,
                sec_type,
                bar_size,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return NormalizationResult(success=True, gaps_detected=0, placeholders_inserted=0)

        # -- Step 2: Look up trading schedule ---------------------------------
        schedule = self._metadata.get_trading_schedule(symbol, sec_type, exchange, currency)
        if schedule is None:
            logger.warning(
                "normalize: no trading schedule found for %s/%s/%s/%s — skipping gap detection",
                symbol,
                sec_type,
                exchange,
                currency,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return NormalizationResult(success=True, gaps_detected=0, placeholders_inserted=0)

        trading_hours_str, liquid_hours_str, timezone_id = schedule

        # -- Step 3: Select session source based on sec_type ------------------
        hours_str = self._select_session_source(
            sec_type=sec_type,
            trading_hours_str=trading_hours_str,
            liquid_hours_str=liquid_hours_str,
        )

        # -- Step 4: Parse sessions and generate expected timestamps -----------
        sessions: list[tuple[datetime, datetime]] = []
        if hours_str:
            sessions = parse_trading_hours(hours_str, timezone_id)

        if not sessions:
            if not hours_str:
                logger.warning(
                    "normalize: empty session source for %s/%s/%s — skipping gap detection",
                    symbol,
                    sec_type,
                    bar_size,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
            else:
                logger.warning(
                    "normalize: failed to parse trading hours for %s/%s/%s — skipping gap detection",
                    symbol,
                    sec_type,
                    bar_size,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
            return NormalizationResult(success=True, gaps_detected=0, placeholders_inserted=0)

        df_min = df.index.min().to_pydatetime()
        df_max = df.index.max().to_pydatetime()

        # Apply optional start/end bounds (narrower of caller vs stored range).
        # If the intersection is empty, _generate_expected_timestamps returns
        # an empty index and the method exits cleanly via the existing guard.
        effective_min = max(df_min, start) if start is not None else df_min
        effective_max = min(df_max, end) if end is not None else df_max

        expected = self._generate_expected_timestamps(sessions, bar_size, effective_min, effective_max)
        if expected.empty:
            return NormalizationResult(success=True, gaps_detected=0, placeholders_inserted=0)

        # -- Step 5: Compute set difference -----------------------------------
        actual_index = df.index
        missing = expected.difference(actual_index)

        if missing.empty:
            return NormalizationResult(success=True, gaps_detected=0, placeholders_inserted=0)

        # -- Step 6: Classify gaps --------------------------------------------
        gap_records = self._classify_gaps(sessions, bar_size, missing)

        # -- Step 7: Persist gap records (idempotent) -------------------------
        self._metadata.delete_data_gaps(symbol, sec_type, bar_size)
        if gap_records:
            self._metadata.record_data_gaps_batch(symbol, sec_type, bar_size, gap_records)

        # -- Step 8: Insert placeholder bars ----------------------------------
        filled_df, placeholders_inserted = self._insert_placeholders(
            df=df,
            missing=missing,
            symbol=symbol,
            bar_size=bar_size,
        )

        # -- Step 9: Contiguity verification + conditional write ---------------
        if placeholders_inserted > 0:
            contiguity_failures = self._verify_contiguity(filled_df, sessions, bar_size)
            if contiguity_failures > 0:
                error_msg = (
                    f"Contiguity verification failed for {symbol}/{sec_type}/{bar_size}: "
                    f"{contiguity_failures} timestamps still missing after placeholder insertion"
                )
                logger.error(
                    "normalize: %s",
                    error_msg,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
                raise RuntimeError(error_msg)

            # Contiguity passed — write normalised DataFrame to disk
            self._store.write(filled_df, symbol, sec_type, bar_size)

        # -- Step 10: Log results ---------------------------------------------
        total_gaps = len(missing)
        missing_bar_count = sum(1 for _, gt in gap_records if gt == "missing_bar")
        missing_session_count = sum(1 for _, gt in gap_records if gt == "missing_session")

        logger.info(
            "normalize: %s/%s/%s — %d gaps detected (missing_bar=%d, missing_session=%d), %d placeholders inserted",
            symbol,
            sec_type,
            bar_size,
            total_gaps,
            missing_bar_count,
            missing_session_count,
            placeholders_inserted,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        for ts, gt in gap_records:
            logger.debug(
                "normalize: gap %s type=%s for %s/%s/%s",
                ts.isoformat(),
                gt,
                symbol,
                sec_type,
                bar_size,
                extra={"domain": "[SYSTEM.DATA]"},
            )

        return NormalizationResult(
            success=True,
            gaps_detected=total_gaps,
            placeholders_inserted=placeholders_inserted,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _select_session_source(
        self,
        sec_type: str,
        trading_hours_str: str | None,  # noqa: ARG002 — reserved for FUT use_rth=0 path
        liquid_hours_str: str | None,
    ) -> str | None:
        """Choose which hours string to parse based on security type.

        Rules:
        - STK/OPT: ALWAYS use liquid_hours (never extended/pre/post-market).
        - FUT: Currently defaults to liquid_hours (use_rth=1 assumption).
          When the download_state table exposes use_rth per contract,
          FUT with use_rth=0 will select ``trading_hours_str`` instead.

        The ``trading_hours_str`` parameter is accepted but unused today —
        it exists so the method signature is stable when the FUT use_rth=0
        branch is wired in (avoids a signature-breaking change later).

        Returns None if the selected source is empty/None.
        """
        # STK and OPT always use liquid_hours — never generate timestamps
        # for pre/post-market or extended hours
        if sec_type in ("STK", "OPT"):
            if not liquid_hours_str:
                return None
            return liquid_hours_str

        # FUT: default use_rth=1 → liquid_hours
        # When Task 5.1 adds use_rth to download_state, FUT with use_rth=0
        # will select trading_hours instead
        if not liquid_hours_str:
            return None
        return liquid_hours_str

    def _insert_placeholders(
        self,
        df: pd.DataFrame,
        missing: pd.DatetimeIndex,
        symbol: str,
        bar_size: str,
    ) -> tuple[pd.DataFrame, int]:
        """Insert zero-volume forward-fill placeholder bars for detected gaps.

        For each missing timestamp that has a preceding actual bar, creates a
        placeholder row where OHLC = preceding bar's close and volume = 0.0.

        Gaps before the first actual bar ("leading gaps") are skipped because
        there is no preceding close value to forward-fill from.

        Parameters
        ----------
        df : pd.DataFrame
            Original OHLCV DataFrame with UTC DatetimeIndex.
        missing : pd.DatetimeIndex
            Sorted UTC-aware index of missing bar timestamps (from gap detection).
        symbol : str
            Ticker symbol (for logging).
        bar_size : str
            Bar size string (for logging).

        Returns
        -------
        tuple[pd.DataFrame, int]
            The augmented DataFrame with placeholders inserted (sorted by index),
            and the count of placeholders that were actually inserted.
            Original bars are never modified.
        """
        first_actual = df.index.min()

        # Split into leading gaps (no preceding bar) and fillable gaps
        leading_mask = missing < first_actual
        leading_gaps = missing[leading_mask]
        fillable_gaps = missing[~leading_mask]

        if len(leading_gaps) > 0:
            logger.warning(
                "normalize: %s/%s — %d leading gaps skipped (no preceding bar for forward-fill)",
                symbol,
                bar_size,
                len(leading_gaps),
                extra={"domain": "[SYSTEM.DATA]"},
            )

        if fillable_gaps.empty:
            return df, 0

        # Build a combined index (original + fillable gaps) to enable ffill lookup
        combined_index = df.index.union(fillable_gaps).sort_values()

        # Reindex the original DataFrame — gap positions become NaN rows
        result = df.reindex(combined_index)

        # Forward-fill the close column to determine prev_close for each gap
        prev_close_series = result["close"].ffill()

        # Identify placeholder rows (those that were NaN before ffill)
        is_placeholder = result.index.isin(fillable_gaps)

        # Set placeholder OHLCV: OHLC = prev_close, volume = 0.0
        result.loc[is_placeholder, "open"] = prev_close_series[is_placeholder]
        result.loc[is_placeholder, "high"] = prev_close_series[is_placeholder]
        result.loc[is_placeholder, "low"] = prev_close_series[is_placeholder]
        result.loc[is_placeholder, "close"] = prev_close_series[is_placeholder]
        result.loc[is_placeholder, "volume"] = 0.0

        # Mark synthetic provenance — True for placeholders, False for real bars
        result["synthetic"] = is_placeholder

        placeholders_inserted = int(is_placeholder.sum())

        return result, placeholders_inserted

    def _verify_contiguity(
        self,
        filled_df: pd.DataFrame,
        sessions: list[tuple[datetime, datetime]],
        bar_size: str,
    ) -> int:
        """Verify the filled DataFrame has a contiguous DatetimeIndex.

        Computes expected timestamps within the DataFrame's actual range
        (first to last bar) and checks that every expected timestamp is
        present in the filled DataFrame's index.

        Parameters
        ----------
        filled_df : pd.DataFrame
            DataFrame after placeholder insertion.
        sessions : list[tuple[datetime, datetime]]
            Trading session tuples used for expected timestamp generation.
        bar_size : str
            IBKR bar size string.

        Returns
        -------
        int
            Number of expected timestamps still missing after insertion.
            Zero means the index is fully contiguous.
        """
        df_min = filled_df.index.min().to_pydatetime()
        df_max = filled_df.index.max().to_pydatetime()

        expected = self._generate_expected_timestamps(sessions, bar_size, df_min, df_max)
        if expected.empty:
            return 0

        still_missing = expected.difference(filled_df.index)
        return len(still_missing)

    def _classify_gaps(
        self,
        sessions: list[tuple[datetime, datetime]],
        bar_size: str,
        missing: pd.DatetimeIndex,
    ) -> list[tuple[datetime, str]]:
        """Classify each missing timestamp as missing_bar or missing_session.

        Classification logic:
        - ``missing_session``: ALL expected bars within a session are absent.
          Recorded once per session with expected_timestamp = session start.
        - ``missing_bar``: some bars in the session are present (partial gap).
          Recorded once per missing timestamp.

        Returns a list of ``(timestamp, gap_type)`` tuples ready for batch
        insertion into the data_gaps table.
        """
        if bar_size not in BAR_PERIOD_SECONDS:
            msg = f"Invalid bar_size {bar_size!r}"
            raise ValueError(msg)

        is_daily = bar_size in ("1 day", "1 week", "1 month")
        period_seconds = BAR_PERIOD_SECONDS[bar_size]
        missing_set = set(missing)

        gap_records: list[tuple[datetime, str]] = []

        for start_utc, end_utc in sessions:
            # Generate ALL expected timestamps for the full session (deliberately
            # unfiltered by df_min/df_max). The `missing` set passed in IS filtered
            # to [df_min, df_max] by the caller. This means a session partially
            # outside the DataFrame range will never satisfy
            # `len(session_missing) == len(session_expected)` — it will always be
            # classified as `missing_bar` (conservative). Only sessions fully
            # within the stored range AND fully absent qualify as `missing_session`.
            if is_daily:
                session_expected = [start_utc]
            else:
                step = timedelta(seconds=period_seconds)
                session_expected = []
                current = start_utc
                while current < end_utc:
                    session_expected.append(current)
                    current += step

            # Find which expected timestamps for this session are missing
            session_missing = [ts for ts in session_expected if ts in missing_set]

            if not session_missing:
                continue

            # Classify: if ALL expected bars in this session are missing → missing_session
            if len(session_missing) == len(session_expected):
                gap_records.append((start_utc, "missing_session"))
            else:
                # Partial gap: record each missing timestamp individually
                gap_records.extend((ts, "missing_bar") for ts in session_missing)

        return gap_records

    def _generate_expected_timestamps(
        self,
        sessions: list[tuple[datetime, datetime]],
        bar_size: str,
        df_min: datetime,
        df_max: datetime,
    ) -> pd.DatetimeIndex:
        """Generate the set of expected bar-open timestamps for gap detection.

        For intraday bar sizes, timestamps are produced at fixed intervals
        from each session's start_utc up to (not including) end_utc.  For
        daily bars (``"1 day"``), a single timestamp per session (the session
        start) is produced.

        Parameters
        ----------
        sessions : list[tuple[datetime, datetime]]
            Sorted list of ``(start_utc, end_utc)`` tuples as returned by
            :func:`parse_trading_hours`.  Both datetimes must be UTC-aware.
        bar_size : str
            IBKR bar size string (e.g., ``"5 mins"``, ``"1 hour"``).  Must be
            a key in :data:`~src.core.const.BAR_PERIOD_SECONDS`.
        df_min : datetime
            Earliest timestamp in the stored DataFrame.  Only expected
            timestamps >= df_min are included in the output.
        df_max : datetime
            Latest timestamp in the stored DataFrame.  Only expected
            timestamps <= df_max are included in the output.

        Returns
        -------
        pd.DatetimeIndex
            Sorted, UTC-aware index of expected bar timestamps within
            [df_min, df_max].

        Raises
        ------
        ValueError
            If ``bar_size`` is not present in ``BAR_PERIOD_SECONDS``.
        """
        if bar_size not in BAR_PERIOD_SECONDS:
            msg = f"Invalid bar_size {bar_size!r} - must be one of {sorted(BAR_PERIOD_SECONDS.keys())}"
            raise ValueError(msg)

        period_seconds: int = BAR_PERIOD_SECONDS[bar_size]
        is_daily: bool = bar_size in ("1 day", "1 week", "1 month")

        timestamps: list[datetime] = []

        for start_utc, end_utc in sessions:
            if is_daily:
                # One timestamp per session (session start = bar open for daily)
                if df_min <= start_utc <= df_max:
                    timestamps.append(start_utc)
            else:
                # Fixed-interval stepping from session start up to (not including) end
                step = timedelta(seconds=period_seconds)
                current = start_utc
                while current < end_utc:
                    if df_min <= current <= df_max:
                        timestamps.append(current)
                    elif current > df_max:
                        # Past the DataFrame's range — no point continuing this session
                        break
                    current += step

        timestamps.sort()
        return pd.DatetimeIndex(timestamps, tz=UTC)
