"""Local-first data resolver with download-if-missing semantics.

``DownloadIfMissingResolver`` checks ``ParquetStore`` for existing data
coverage before initiating any TWS connection.  When data is missing or
partial, it downloads only the gap range via ``StandaloneDownloadService``
and merges the result.  Supports three resolution modes:

- ``"local_only"``: Never connect to TWS.
- ``"download_if_missing"``: Download gaps, fall back to local on failure.
- ``"force_download"``: Always re-download; raise on failure.

Design decisions
----------------
* **Local-first** — ParquetStore is checked before any network I/O to
  minimise unnecessary TWS connections and pacing budget consumption.
* **Gap-only downloads** — Only the missing date range is requested,
  reducing bandwidth and pacing budget.
* **Graceful degradation** — In ``download_if_missing`` mode, TWS
  failures return whatever local data is available with a structured
  status indicator so callers can make informed staleness decisions.

No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

import pandas as pd

from src.core.errors import IBKRConnectionError
from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from datetime import datetime

    from src.data.historical.models import ContractSpec


__all__: list[str] = ["DownloadIfMissingResolver", "ResolverResult"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


class ResolverResult:
    """Result of a resolve() call with data + status metadata.

    Attributes
    ----------
    data : pd.DataFrame | None
        The resolved OHLCV DataFrame filtered to the requested range,
        or None if no data is available.
    status : str
        One of: ``"full"``, ``"partial_local_only"``, ``"downloaded"``,
        ``"not_found"``.
    message : str
        Human-readable context about the resolution outcome.
    """

    def __init__(
        self,
        data: pd.DataFrame | None,
        status: str,
        message: str = "",
    ) -> None:
        self.data: pd.DataFrame | None = data
        self.status: str = status
        self.message: str = message


class DownloadIfMissingResolver:
    """Local-first data resolver that downloads missing ranges on demand.

    Checks ParquetStore first.  If data is missing or partial, connects
    to TWS and downloads only the gap.  Supports three modes:

    - ``"local_only"``: Never connect to TWS.
    - ``"download_if_missing"``: Download gaps, fall back to local on
      TWS failure.
    - ``"force_download"``: Always re-download regardless of local state.

    Args:
        store: ParquetStore instance for local data access.
        download_service: StandaloneDownloadService for TWS downloads.

    Raises:
        TypeError: If store or download_service are wrong type.
    """

    def __init__(
        self,
        store: ParquetStore,
        download_service: StandaloneDownloadService,
    ) -> None:
        if not isinstance(store, ParquetStore):
            raise TypeError(f"store must be a ParquetStore instance, got {type(store).__name__!r}")
        if not isinstance(download_service, StandaloneDownloadService):
            raise TypeError(
                f"download_service must be a StandaloneDownloadService instance, "
                f"got {type(download_service).__name__!r}"
            )
        self._store = store
        self._service = download_service

    def resolve(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
        mode: Literal["local_only", "download_if_missing", "force_download"] = "download_if_missing",
    ) -> ResolverResult:
        """Resolve data for a contract, downloading if necessary.

        Args:
            contract_spec: The contract to resolve.
            bar_size: IBKR barSizeSetting string.
            start_date: UTC start of requested range.
            end_date: UTC end of requested range.
            mode: Resolution strategy.

        Returns:
            ResolverResult with data (DataFrame or None) and status.

        Raises:
            IBKRConnectionError: Only in ``"force_download"`` mode on TWS
                failure.
            MarketHoursError: If download needed during market hours.
            ValueError: If mode is not a valid option.
        """
        if mode not in ("local_only", "download_if_missing", "force_download"):
            raise ValueError(
                f"Invalid mode {mode!r}. Must be one of: 'local_only', 'download_if_missing', 'force_download'"
            )

        symbol = contract_spec.symbol
        sec_type = contract_spec.sec_type

        logger.debug(
            "resolve: symbol=%s sec_type=%s bar_size=%r mode=%s range=[%s, %s]",
            symbol,
            sec_type,
            bar_size,
            mode,
            start_date.isoformat(),
            end_date.isoformat(),
            extra=_DOMAIN,
        )

        if mode == "force_download":
            return self._force_download(contract_spec, bar_size, start_date, end_date)

        if mode == "local_only":
            return self._local_only(contract_spec, bar_size, start_date, end_date)

        # mode == "download_if_missing"
        return self._download_if_missing(contract_spec, bar_size, start_date, end_date)

    # ------------------------------------------------------------------
    # Private mode handlers
    # ------------------------------------------------------------------

    def _local_only(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
    ) -> ResolverResult:
        """Return only locally available data without any TWS connection."""
        symbol = contract_spec.symbol
        sec_type = contract_spec.sec_type

        df = self._store.read(symbol, sec_type, bar_size)
        if df is None:
            logger.info(
                "resolve[local_only]: no local data for %s/%s/%s",
                sec_type,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
            return ResolverResult(
                data=None,
                status="not_found",
                message=f"No local data for {symbol}/{sec_type}/{bar_size}",
            )

        filtered = self._filter_range(df, start_date, end_date)
        if filtered.empty:
            logger.info(
                "resolve[local_only]: local data exists but does not cover requested range for %s/%s/%s",
                sec_type,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
            return ResolverResult(
                data=None,
                status="not_found",
                message=(
                    f"Local data for {symbol}/{sec_type}/{bar_size} does not "
                    f"cover requested range [{start_date}, {end_date}]"
                ),
            )

        logger.info(
            "resolve[local_only]: returning %d local rows for %s/%s/%s",
            len(filtered),
            sec_type,
            symbol,
            bar_size,
            extra=_DOMAIN,
        )
        return ResolverResult(
            data=filtered,
            status="full",
            message=f"Local data returned ({len(filtered)} rows)",
        )

    def _download_if_missing(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
    ) -> ResolverResult:
        """Check local coverage, download gaps, fall back on failure."""
        symbol = contract_spec.symbol
        sec_type = contract_spec.sec_type

        existing_range = self._store.get_existing_range(symbol, sec_type, bar_size)

        # Case 1: No local data at all — download full range.
        if existing_range is None:
            logger.info(
                "resolve[download_if_missing]: no local data for %s/%s/%s — downloading full range",
                sec_type,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
            return self._attempt_download(
                contract_spec,
                bar_size,
                start_date,
                end_date,
                requested_start=start_date,
                requested_end=end_date,
                fallback_df=None,
            )

        local_start, local_end = existing_range

        # Case 2: Full coverage — requested range within local bounds.
        if local_start <= start_date and local_end >= end_date:
            logger.info(
                "resolve[download_if_missing]: full local coverage for %s/%s/%s",
                sec_type,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
            df = self._store.read(symbol, sec_type, bar_size)
            filtered = self._filter_range(df, start_date, end_date)
            return ResolverResult(
                data=filtered,
                status="full",
                message=f"Full local coverage ({len(filtered)} rows)",
            )

        # Case 3: Partial coverage — calculate gap(s) and download.
        logger.info(
            "resolve[download_if_missing]: partial local coverage for %s/%s/%s local=[%s, %s] requested=[%s, %s]",
            sec_type,
            symbol,
            bar_size,
            local_start.isoformat(),
            local_end.isoformat(),
            start_date.isoformat(),
            end_date.isoformat(),
            extra=_DOMAIN,
        )

        # Determine the gap range to download.
        gap_start, gap_end = self._calculate_gap(start_date, end_date, local_start, local_end)

        # Read existing local data for fallback purposes.
        local_df = self._store.read(symbol, sec_type, bar_size)
        fallback_filtered = self._filter_range(local_df, start_date, end_date) if local_df is not None else None

        return self._attempt_download(
            contract_spec,
            bar_size,
            gap_start,
            gap_end,
            requested_start=start_date,
            requested_end=end_date,
            fallback_df=fallback_filtered,
        )

    def _force_download(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
    ) -> ResolverResult:
        """Always re-download; raise on failure (true fail-fast)."""
        symbol = contract_spec.symbol
        sec_type = contract_spec.sec_type

        logger.info(
            "resolve[force_download]: downloading full range for %s/%s/%s",
            sec_type,
            symbol,
            bar_size,
            extra=_DOMAIN,
        )

        try:
            result = self._service.run_batch(
                specs=[contract_spec],
                bar_size=bar_size,
                start_date=start_date,
                end_date=end_date,
            )
        except IBKRConnectionError:
            logger.error(
                "resolve[force_download]: TWS connection failed for %s/%s/%s — "
                "raising IBKRConnectionError (force_download never falls back)",
                sec_type,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
            raise

        # After successful download, re-read from store for merged data.
        df = self._store.read(symbol, sec_type, bar_size)
        if df is None:
            # Download returned but no data written (e.g., all results failed).
            logger.warning(
                "resolve[force_download]: download completed but no data in store for %s/%s/%s",
                sec_type,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
            return ResolverResult(
                data=None,
                status="not_found",
                message=(
                    f"Download completed but no data stored for "
                    f"{symbol}/{sec_type}/{bar_size} "
                    f"(batch result: {result.total_contracts} contracts)"
                ),
            )

        filtered = self._filter_range(df, start_date, end_date)
        logger.info(
            "resolve[force_download]: download complete for %s/%s/%s — %d rows",
            sec_type,
            symbol,
            bar_size,
            len(filtered),
            extra=_DOMAIN,
        )
        return ResolverResult(
            data=filtered if not filtered.empty else None,
            status="downloaded",
            message=f"Force-downloaded ({len(filtered)} rows)",
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _attempt_download(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        download_start: datetime,
        download_end: datetime,
        requested_start: datetime,
        requested_end: datetime,
        fallback_df: pd.DataFrame | None,
    ) -> ResolverResult:
        """Attempt a download; on failure, return fallback local data.

        Used by ``download_if_missing`` mode. Falls back gracefully on
        IBKRConnectionError — returns whatever local data is available.
        MarketHoursError is NOT caught here (propagated to caller).
        """
        symbol = contract_spec.symbol
        sec_type = contract_spec.sec_type

        try:
            self._service.run_batch(
                specs=[contract_spec],
                bar_size=bar_size,
                start_date=download_start,
                end_date=download_end,
            )
        except IBKRConnectionError as exc:
            logger.warning(
                "resolve[download_if_missing]: TWS connection failed for %s/%s/%s — "
                "falling back to local data. Error: %s",
                sec_type,
                symbol,
                bar_size,
                exc,
                extra=_DOMAIN,
            )
            if fallback_df is not None and not fallback_df.empty:
                return ResolverResult(
                    data=fallback_df,
                    status="partial_local_only",
                    message=(f"TWS connection failed; returning partial local data ({len(fallback_df)} rows)"),
                )
            return ResolverResult(
                data=None,
                status="partial_local_only",
                message="TWS connection failed; no local data available",
            )

        # Download succeeded — re-read from store for merged data.
        df = self._store.read(symbol, sec_type, bar_size)
        if df is None:
            logger.warning(
                "resolve[download_if_missing]: download completed but no data in store for %s/%s/%s",
                sec_type,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
            if fallback_df is not None and not fallback_df.empty:
                return ResolverResult(
                    data=fallback_df,
                    status="partial_local_only",
                    message="Download produced no data; returning local fallback",
                )
            return ResolverResult(
                data=None,
                status="not_found",
                message="Download produced no data and no local fallback available",
            )

        # Filter to the caller's originally requested range.
        filtered = self._filter_range(df, requested_start, requested_end)
        logger.info(
            "resolve[download_if_missing]: download complete for %s/%s/%s — %d rows",
            sec_type,
            symbol,
            bar_size,
            len(filtered),
            extra=_DOMAIN,
        )
        return ResolverResult(
            data=filtered if not filtered.empty else None,
            status="downloaded",
            message=f"Downloaded and merged ({len(filtered)} rows)",
        )

    @staticmethod
    def _calculate_gap(
        start_date: datetime,
        end_date: datetime,
        local_start: datetime,
        local_end: datetime,
    ) -> tuple[datetime, datetime]:
        """Calculate the date range of the gap to download.

        Supports both suffix gaps (local ends before requested end) and
        prefix gaps (requested start before local start).  When both
        exist, downloads the wider range encompassing both gaps.

        Returns:
            (gap_start, gap_end) tuple.
        """
        # Suffix gap: local data ends before the requested end.
        has_suffix_gap = local_end < end_date
        # Prefix gap: requested start is before local data begins.
        has_prefix_gap = start_date < local_start

        if has_prefix_gap and has_suffix_gap:
            # Both gaps — download the full range (store handles merge).
            return start_date, end_date
        if has_suffix_gap:
            # Only suffix gap — download from where local ends to requested end.
            return local_end, end_date
        # Only prefix gap.
        return start_date, local_start

    @staticmethod
    def _filter_range(
        df: pd.DataFrame | None,
        start_date: datetime,
        end_date: datetime,
    ) -> pd.DataFrame:
        """Filter DataFrame to the requested date range (inclusive).

        Returns an empty DataFrame if df is None or filter yields no rows.
        Handles both timezone-aware and naive datetime inputs.
        """
        if df is None or df.empty:
            return pd.DataFrame()

        # Convert to pd.Timestamp preserving existing tz, or localizing if naive.
        ts_start = pd.Timestamp(start_date)
        ts_end = pd.Timestamp(end_date)

        if ts_start.tzinfo is None:
            ts_start = ts_start.tz_localize("UTC")
        if ts_end.tzinfo is None:
            ts_end = ts_end.tz_localize("UTC")

        mask = (df.index >= ts_start) & (df.index <= ts_end)
        return df.loc[mask]
