"""Orchestration layer for the Historical Data Downloader.

``HistoricalDownloader`` coordinates chunked historical bar retrieval from
IBKR via ``ResearchClient``, atomic Parquet storage via ``ParquetStore``,
and resumable download state tracking via ``MetadataIndex``.

Design decisions
----------------
* **ResearchClient owns retry/backoff for error codes 162 and 321.**
  The client exhausts its own per-code retry budget before raising
  ``IBKRError``.  The downloader therefore treats ``IBKRError`` as a
  terminal signal for a chunk and records a gap — it never re-issues the
  same request after the client has already given up.

* **Error 354 (fatal / not subscribed)** — raised by the client as
  ``IBKRError(severity="fatal", error_code=354)``.  The downloader marks the
  contract ``subscription_missing`` in ``MetadataIndex`` and skips all
  remaining chunks, returning status ``"skipped"``.

* **Error 366 (no data)** — the client returns an empty list ``[]``
  (never raises).  The downloader records a gap with reason ``"no_data"``
  and continues to the next chunk.

* **IBKRConnectionError (network / timeout)** — fatal for the current
  contract but the batch loop continues.  Returns status ``"failed"``.

* **Pacing** — 11-second ``time.sleep()`` between successive
  ``fetch_historical_data()`` calls, placed *after* each call completes
  (per ibkr_market_data.md §1).  The sleep is skipped after the last chunk
  of a contract to avoid unnecessary delay before moving to the next one.

* **Chunking** — walks backwards in time from ``end_date`` to ``start_date``
  using ``MAX_DURATION_MAP[bar_size]`` as the ceiling per chunk.  Each chunk
  uses ``DURATION_STR_MAP[bar_size]`` as the literal ``durationStr`` argument.

* **Resumability** — before chunking, ``MetadataIndex.get_last_downloaded()``
  is queried.  If a prior download exists, ``start_date`` is advanced to
  ``last_downloaded + 1 microsecond`` so already-fetched history is not
  re-requested.

* **Bar merge** — all bars collected across chunks are concatenated once into
  a single DataFrame, deduplicated on the timestamp index (keeping the later
  chunk's bar on collision), sorted ascending, then handed to
  ``ParquetStore.write()`` in a single atomic call.

No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import pandas as pd
from ibapi.contract import Contract

from src.core.const import BAR_PERIOD_SECONDS, DURATION_STR_MAP, MAX_DURATION_MAP
from src.core.errors import IBKRConnectionError, IBKRError
from src.data.historical.metadata import MetadataIndex, currency_conflict
from src.data.historical.models import (
    BatchResult,
    ContractResult,
    ContractSpec,
    EquitySpec,
    FutureSpec,
    OptionSpec,
)
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.progress import ProgressEvent


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.data.research_client import ResearchClient


__all__: list[str] = ["HistoricalDownloader"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# IBKR error codes surfaced by the downloader layer (after client exhausts
# its own retry budget).
_ERROR_354_NOT_SUBSCRIBED: int = 354

# Gap reason strings — stored in MetadataIndex.download_gaps.reason.
_GAP_REASON_NO_DATA: str = "no_data"
_GAP_REASON_SERVER_ERROR: str = "server_error"
_GAP_REASON_NETWORK_ERROR: str = "network_error"

# Mandatory inter-request pacing delay (ibkr_market_data.md §1).
_PACING_SLEEP_SECONDS: float = 11.0

# IBKR endDateTime format (ibkr_market_data.md §2).
_IBKR_DT_FORMAT: str = "%Y%m%d %H:%M:%S UTC"

# Minimum advance of the resume start date past the last-downloaded timestamp.
_RESUME_ADVANCE: timedelta = timedelta(microseconds=1)


# ---------------------------------------------------------------------------
# Internal dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ChunkSpec:
    """A single compliant reqHistoricalData request descriptor.

    Attributes:
        end_datetime:  IBKR-formatted ``endDateTime`` string.
        duration_str:  IBKR ``durationStr`` literal (e.g. ``"1 Y"``).
        bar_size:      IBKR ``barSizeSetting`` string.
        chunk_start:   Approximate UTC start of this chunk (for gap recording).
        chunk_end:     Approximate UTC end of this chunk (for gap recording).
    """

    end_datetime: str
    duration_str: str
    bar_size: str
    chunk_start: datetime
    chunk_end: datetime


@dataclass
class _SegmentFetchResult:
    """Aggregated result from fetching all chunks within one download segment.

    Attributes:
        bars:                  All successfully fetched bar dicts.
        chunks_failed:         Number of chunks that errored.
        skipped_subscription:  True if error 354 was encountered.
        last_network_error:    Descriptive string if a network abort occurred.
    """

    bars: list[dict[str, Any]]
    chunks_failed: int
    skipped_subscription: bool
    last_network_error: str | None


# ---------------------------------------------------------------------------
# HistoricalDownloader
# ---------------------------------------------------------------------------


class HistoricalDownloader:
    """Orchestrates chunked historical OHLCV downloads from IBKR.

    All three collaborators are injected at construction time.  There are no
    optional parameters — absent any dependency the constructor raises
    ``TypeError`` immediately (fail-fast).

    Args:
        client:   Connected (or connectable) ``ResearchClient`` instance.
        store:    ``ParquetStore`` instance targeting the correct storage root.
        metadata: ``MetadataIndex`` instance pointing at the metadata SQLite DB.

    Raises:
        TypeError: If any argument is ``None`` or the wrong type.
    """

    def __init__(
        self,
        client: ResearchClient,
        store: ParquetStore,
        metadata: MetadataIndex,
    ) -> None:
        # --- fail-fast dependency validation (Execution Constraint §2) ---
        if client is None:
            raise TypeError("client must not be None; pass a ResearchClient instance")
        if store is None:
            raise TypeError("store must not be None; pass a ParquetStore instance")
        if metadata is None:
            raise TypeError("metadata must not be None; pass a MetadataIndex instance")

        # Import lazily to validate type without creating a hard top-level
        # dependency that would require ibapi at module-import time in tests.
        from src.data.research_client import ResearchClient as _ResearchClient

        if not isinstance(client, _ResearchClient):
            raise TypeError(f"client must be a ResearchClient instance, got {type(client).__name__!r}")
        if not isinstance(store, ParquetStore):
            raise TypeError(f"store must be a ParquetStore instance, got {type(store).__name__!r}")
        if not isinstance(metadata, MetadataIndex):
            raise TypeError(f"metadata must be a MetadataIndex instance, got {type(metadata).__name__!r}")

        self._client: ResearchClient = client
        self._store: ParquetStore = store
        self._metadata: MetadataIndex = metadata

        logger.debug(
            "HistoricalDownloader initialised",
            extra=_DOMAIN,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def download(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> ContractResult:
        """Download historical bars for a single contract.

        Implements the full pipeline with bidirectional gap detection:

        1. Extract symbol / sec_type / exchange / currency from *contract_spec*.
        2. Compute download segments — backward gap, forward gap, or full range.
        3. Build the ibapi ``Contract`` object.
        4. For each segment: generate compliant time chunks, fetch each chunk.
        5. Merge all collected bars, write to ``ParquetStore``, update
           ``MetadataIndex`` with both first and last timestamps.

        Args:
            contract_spec: Validated Pydantic spec (EquitySpec / OptionSpec /
                           FutureSpec).
            bar_size:      IBKR ``barSizeSetting`` string.  Must be a member of
                           ``VALID_BAR_SIZES``.
            start_date:    UTC start of the requested date range (inclusive).
            end_date:      UTC end of the requested date range (inclusive).

        Returns:
            ``ContractResult`` with status ``"success"``, ``"partial"``,
            ``"failed"``, or ``"skipped"`` and the bar count written.
        """
        symbol: str = contract_spec.symbol
        sec_type: str = contract_spec.sec_type
        exchange: str = self._get_exchange(contract_spec)
        currency: str = contract_spec.currency

        logger.info(
            "download: starting %s/%s bar_size=%r range=[%s, %s]",
            symbol,
            sec_type,
            bar_size,
            start_date.isoformat(),
            end_date.isoformat(),
            extra=_DOMAIN,
        )

        conflict = currency_conflict(
            self._metadata,
            symbol,
            sec_type,
            bar_size,
            currency,
            has_bars=self._store.exists(symbol, sec_type, bar_size),
        )
        if conflict is not None:
            logger.error("download: %s", conflict, extra=_DOMAIN)
            return ContractResult(
                symbol=symbol,
                sec_type=sec_type,
                bar_size=bar_size,
                status="failed",
                bars_downloaded=0,
                error_message=conflict,
            )

        # --- compute download segments (backward + forward gaps) ---
        segments = self._compute_download_segments(
            symbol,
            sec_type,
            exchange,
            currency,
            bar_size,
            start_date,
            end_date,
        )

        if not segments:
            logger.info(
                "download: %s/%s already up-to-date for [%s, %s] — nothing to fetch",
                symbol,
                sec_type,
                start_date.isoformat(),
                end_date.isoformat(),
                extra=_DOMAIN,
            )
            return ContractResult(
                symbol=symbol,
                sec_type=sec_type,
                bar_size=bar_size,
                status="success",
                bars_downloaded=0,
                error_message=None,
            )

        ibapi_contract: Contract = self._build_contract(contract_spec)

        # --- fetch all segments ---
        result = self._fetch_all_segments(
            ibapi_contract=ibapi_contract,
            segments=segments,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            bar_size=bar_size,
            progress_callback=progress_callback,
        )

        return self._finalise_download(
            result=result,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            bar_size=bar_size,
            requested_start=start_date,
            requested_end=end_date,
        )

    def _fetch_all_segments(
        self,
        ibapi_contract: Contract,
        segments: list[tuple[datetime, datetime]],
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> _SegmentFetchResult:
        """Iterate over download segments, fetching chunks for each.

        Returns an aggregated :class:`_SegmentFetchResult` covering all
        segments.  Aborts early on subscription-missing or network errors
        when no bars have been collected yet.
        """
        all_bars: list[dict[str, Any]] = []
        chunks_failed: int = 0
        skipped_subscription: bool = False
        last_network_error: str | None = None
        cumulative_chunks: int = 0

        # Pre-generate all segment chunks to know the total count for progress.
        segment_chunks: list[tuple[datetime, datetime, list[_ChunkSpec]]] = []
        total_chunks: int = 0
        for seg_start, seg_end in segments:
            chunks = self._generate_chunks(seg_start, seg_end, bar_size)
            segment_chunks.append((seg_start, seg_end, chunks))
            total_chunks += len(chunks)

        for seg_idx, (seg_start, seg_end, chunks) in enumerate(segment_chunks):
            logger.info(
                "download: %s/%s — segment %d/%d [%s, %s]",
                symbol,
                sec_type,
                seg_idx + 1,
                len(segment_chunks),
                seg_start.isoformat(),
                seg_end.isoformat(),
                extra=_DOMAIN,
            )

            seg_result = self._fetch_segment_chunks(
                ibapi_contract=ibapi_contract,
                chunks=chunks,
                symbol=symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                seg_idx=seg_idx,
                total_segments=len(segment_chunks),
                cumulative_chunks=cumulative_chunks,
                total_chunks=total_chunks,
                progress_callback=progress_callback,
            )

            all_bars.extend(seg_result.bars)
            chunks_failed += seg_result.chunks_failed
            cumulative_chunks += len(chunks)

            if seg_result.skipped_subscription:
                skipped_subscription = True
                break
            if seg_result.last_network_error is not None:
                last_network_error = seg_result.last_network_error
                if not all_bars:
                    break

        return _SegmentFetchResult(
            bars=all_bars,
            chunks_failed=chunks_failed,
            skipped_subscription=skipped_subscription,
            last_network_error=last_network_error,
        )

    def _fetch_segment_chunks(  # noqa: PLR0913
        self,
        ibapi_contract: Contract,
        chunks: list[_ChunkSpec],
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        seg_idx: int,
        total_segments: int,
        cumulative_chunks: int,
        total_chunks: int,
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> _SegmentFetchResult:
        """Fetch all chunks within a single download segment.

        Handles per-chunk progress emission, pacing, and abort conditions.
        Progress percentage is computed against *total_chunks* (across all
        segments) so it is guaranteed to be monotonically non-decreasing.
        """
        all_bars: list[dict[str, Any]] = []
        chunks_failed: int = 0
        skipped_subscription: bool = False
        last_network_error: str | None = None

        for idx, chunk in enumerate(chunks):
            is_very_last = (idx == len(chunks) - 1) and (seg_idx == total_segments - 1)

            bars, should_abort = self._execute_chunk(
                ibapi_contract=ibapi_contract,
                chunk=chunk,
                symbol=symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
            )

            abort_after_emit = False
            if bars is None:
                chunks_failed += 1
                if should_abort == "subscription_missing":
                    skipped_subscription = True
                    abort_after_emit = True
                elif should_abort == "network":
                    last_network_error = f"Network error on segment {seg_idx + 1}, chunk {idx + 1}"
                    abort_after_emit = True
            else:
                all_bars.extend(bars)

            if progress_callback is not None:
                progress_callback(
                    ProgressEvent(
                        event_type="chunk_complete",
                        symbol=symbol,
                        bars_downloaded=len(all_bars),
                        percentage=((cumulative_chunks + idx + 1) / max(total_chunks, 1)) * 100.0,
                        status="in_progress",
                    )
                )

            if abort_after_emit:
                break

            if not is_very_last:
                self._pace()

        return _SegmentFetchResult(
            bars=all_bars,
            chunks_failed=chunks_failed,
            skipped_subscription=skipped_subscription,
            last_network_error=last_network_error,
        )

    def _finalise_download(
        self,
        result: _SegmentFetchResult,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        requested_start: datetime,
        requested_end: datetime,
    ) -> ContractResult:
        """Build DataFrame, write to Parquet, update metadata, return result."""
        if result.skipped_subscription:
            return ContractResult(
                symbol=symbol,
                sec_type=sec_type,
                bar_size=bar_size,
                status="skipped",
                bars_downloaded=0,
                error_message="Market data subscription missing (error 354)",
            )

        if result.last_network_error is not None and not result.bars:
            return ContractResult(
                symbol=symbol,
                sec_type=sec_type,
                bar_size=bar_size,
                status="failed",
                bars_downloaded=0,
                error_message=result.last_network_error,
            )

        if not result.bars:
            empty_status: Literal["failed", "success"] = "failed" if result.chunks_failed > 0 else "success"
            return ContractResult(
                symbol=symbol,
                sec_type=sec_type,
                bar_size=bar_size,
                status=empty_status,
                bars_downloaded=0,
                error_message="No bars returned for any chunk" if result.chunks_failed > 0 else None,
            )

        df = self._build_dataframe(result.bars)
        self._store.write(df, symbol, sec_type, bar_size)

        # Update metadata with the REQUESTED date range as the coverage
        # boundary, not the actual bar timestamps.  This prevents false
        # gaps when the first/last trading day doesn't coincide with the
        # requested start/end (weekends, holidays).  Example: requesting
        # Jan 1 - Mar 1 yields first bar Jan 2 and last bar Feb 28, but
        # the metadata should record the full Jan 1 - Mar 1 as covered.
        existing_first, existing_last = self._metadata.get_download_range(
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            bar_size=bar_size,
        )
        final_first = min(requested_start, existing_first) if existing_first else requested_start
        final_last = max(requested_end, existing_last) if existing_last else requested_end

        self._metadata.update_download_range(
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            bar_size=bar_size,
            first_timestamp=final_first,
            last_timestamp=final_last,
        )

        bars_written = len(df)
        partial = result.chunks_failed > 0 or result.last_network_error is not None
        final_status: str = "partial" if partial else "success"

        logger.info(
            "download: %s/%s complete — status=%s bars=%d range=[%s, %s]",
            symbol,
            sec_type,
            final_status,
            bars_written,
            final_first.isoformat(),
            final_last.isoformat(),
            extra=_DOMAIN,
        )

        return ContractResult(
            symbol=symbol,
            sec_type=sec_type,
            bar_size=bar_size,
            status=final_status,  # type: ignore[arg-type]
            bars_downloaded=bars_written,
            error_message=None,
        )

    def download_batch(
        self,
        specs: list[tuple[ContractSpec, str, datetime, datetime]],
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> BatchResult:
        """Download historical bars for a list of contracts.

        Each entry is a ``(contract_spec, bar_size, start_date, end_date)``
        tuple.  An empty list is handled immediately with no network traffic.
        Errors on individual contracts are isolated — the batch loop always
        processes all N entries.

        Args:
            specs: List of ``(ContractSpec, bar_size, start_date, end_date)``
                   tuples.
            progress_callback: Optional callable receiving ``ProgressEvent``
                               instances for real-time progress tracking.

        Returns:
            ``BatchResult`` with ``total_contracts == len(specs)`` and one
            ``ContractResult`` per entry in submission order.
        """
        if not specs:
            logger.debug("download_batch: empty spec list — returning immediately", extra=_DOMAIN)
            return BatchResult(total_contracts=0, results=[])

        results: list[ContractResult] = []
        cumulative_bars: int = 0

        for idx, (contract_spec, bar_size, start_date, end_date) in enumerate(specs):
            logger.info(
                "download_batch: processing contract %d/%d — %s/%s",
                idx + 1,
                len(specs),
                contract_spec.symbol,
                contract_spec.sec_type,
                extra=_DOMAIN,
            )
            try:
                result = self.download(contract_spec, bar_size, start_date, end_date, progress_callback)
            except Exception as exc:
                # Catch-all at the batch boundary to guarantee Property 11.
                # Individual errors are isolated; the loop continues.
                logger.error(
                    "download_batch: unexpected exception for %s/%s — %r",
                    contract_spec.symbol,
                    contract_spec.sec_type,
                    exc,
                    extra=_DOMAIN,
                )
                result = ContractResult(
                    symbol=contract_spec.symbol,
                    sec_type=contract_spec.sec_type,
                    bar_size=bar_size,
                    status="failed",
                    bars_downloaded=0,
                    error_message=str(exc),
                )
            results.append(result)
            cumulative_bars += result.bars_downloaded

            # Emit symbol_complete progress event after each symbol.
            if progress_callback is not None:
                is_last = idx == len(specs) - 1
                progress_callback(
                    ProgressEvent(
                        event_type="symbol_complete",
                        symbol=contract_spec.symbol,
                        symbols_completed=idx + 1,
                        symbols_total=len(specs),
                        bars_downloaded=cumulative_bars,
                        percentage=((idx + 1) / len(specs)) * 100.0,
                        status="complete" if is_last else "in_progress",
                    )
                )

        return BatchResult(total_contracts=len(specs), results=results)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_contract(self, spec: ContractSpec) -> Contract:
        """Convert a ``ContractSpec`` into an ibapi ``Contract`` object.

        Maps every Pydantic field to the corresponding ibapi attribute.
        No optional fields are left unset for the required contract type.

        Args:
            spec: Validated Pydantic spec instance.

        Returns:
            Populated ibapi ``Contract`` ready for ``reqHistoricalData``.
        """
        c = Contract()

        if isinstance(spec, EquitySpec):
            c.secType = "STK"
            c.symbol = spec.symbol
            c.exchange = spec.exchange
            c.primaryExchange = spec.primary_exchange
            c.currency = spec.currency

        elif isinstance(spec, OptionSpec):
            c.secType = "OPT"
            c.symbol = spec.symbol
            c.exchange = spec.exchange
            c.currency = spec.currency
            c.strike = spec.strike
            c.right = spec.right
            c.lastTradeDateOrContractMonth = spec.last_trade_date
            c.multiplier = spec.multiplier

        elif isinstance(spec, FutureSpec):
            c.secType = "FUT"
            c.symbol = spec.symbol
            c.exchange = spec.exchange
            c.currency = spec.currency
            c.lastTradeDateOrContractMonth = spec.last_trade_date
            c.multiplier = spec.multiplier

        else:
            # Exhaustive guard — ContractSpec union cannot add new types without
            # updating this method.  If this branch is reached the union was
            # extended without updating _build_contract.
            raise TypeError(f"Unsupported ContractSpec type: {type(spec).__name__!r}")

        logger.debug(
            "_build_contract: %s secType=%s exchange=%s currency=%s",
            c.symbol,
            c.secType,
            c.exchange,
            c.currency,
            extra=_DOMAIN,
        )
        return c

    def _generate_chunks(
        self,
        start: datetime,
        end: datetime,
        bar_size: str,
    ) -> list[_ChunkSpec]:
        """Segment a date range into compliant ``reqHistoricalData`` chunks.

        Walks *backwards* in time from *end* to *start*.  Each chunk uses the
        maximum compliant duration for *bar_size* (from ``MAX_DURATION_MAP``)
        as the step size.  The ``durationStr`` passed to IBKR is computed
        to tightly fit the actual chunk span — never requesting more data
        than the window covers.

        Args:
            start:    UTC start of the requested range (inclusive).
            end:      UTC end of the requested range (inclusive).
            bar_size: IBKR ``barSizeSetting`` string.

        Returns:
            Ordered list of ``_ChunkSpec`` objects, chronologically ascending
            (first chunk covers earliest dates, last chunk covers most recent).

        Raises:
            ValueError: If *bar_size* is not present in ``MAX_DURATION_MAP``.
        """
        if bar_size not in MAX_DURATION_MAP:
            raise ValueError(
                f"bar_size {bar_size!r} is not a valid IBKR barSizeSetting; must be one of {sorted(MAX_DURATION_MAP)}"
            )

        max_delta: timedelta = MAX_DURATION_MAP[bar_size]

        chunks: list[_ChunkSpec] = []
        chunk_end: datetime = end

        while chunk_end > start:
            # The chunk covers [chunk_end - max_delta, chunk_end], but never
            # earlier than *start*.
            chunk_start = max(chunk_end - max_delta, start)

            # Compute a tight durationStr that covers exactly [chunk_start, chunk_end]
            # rather than always using the maximum.
            actual_span: timedelta = chunk_end - chunk_start
            duration_str = self._tight_duration_str(actual_span, bar_size)

            end_dt_str: str = chunk_end.strftime(_IBKR_DT_FORMAT)

            chunks.append(
                _ChunkSpec(
                    end_datetime=end_dt_str,
                    duration_str=duration_str,
                    bar_size=bar_size,
                    chunk_start=chunk_start,
                    chunk_end=chunk_end,
                )
            )

            chunk_end = chunk_start

        # Reverse so the list is chronologically ascending (oldest first).
        chunks.reverse()
        return chunks

    @staticmethod
    def _tight_duration_str(span: timedelta, bar_size: str) -> str:
        """Compute the tightest valid IBKR durationStr that covers *span*.

        IBKR accepts duration strings in these units: S (seconds), D (day),
        W (week), M (month), Y (year).  We pick the smallest unit that
        covers the full span without exceeding IBKR's max for the bar size.

        Special case: if the span equals or exceeds the max for the bar size,
        fall back to the pre-computed ``DURATION_STR_MAP`` maximum.

        IBKR constraint: daily and coarser bars reject second-based durations,
        and all bar sizes reject ``> 86400 S``.  This method guarantees a
        minimum of ``"1 D"`` for daily/weekly/monthly bar sizes, and promotes
        to day-based units whenever the span reaches or exceeds one full day.
        """
        max_delta = MAX_DURATION_MAP[bar_size]
        if span >= max_delta:
            return DURATION_STR_MAP[bar_size]

        total_seconds = int(span.total_seconds())
        total_days = span.days

        # Bar sizes that should never use second-based durations.
        _day_or_coarser = {"1 day", "1 week", "1 month"}
        _max_seconds_duration = 86400  # IBKR rejects > 86400 S for any bar size

        # For very short spans (sub-day), use seconds — but only for
        # intraday bar sizes and when total_seconds <= 86400.
        if total_days < 1 and bar_size not in _day_or_coarser and total_seconds <= _max_seconds_duration:
            return f"{total_seconds + 60} S"

        # Promote to days: at least 1 D for any span that reaches here.
        effective_days = max(total_days + 1, 1)

        # For spans up to 6 days, use days
        days_boundary = 6
        if total_days <= days_boundary:
            return f"{effective_days} D"

        # For spans up to 4 weeks, use weeks (round up)
        weeks_boundary = 28
        if total_days <= weeks_boundary:
            weeks = (total_days + 6) // 7  # ceiling division
            return f"{weeks} W"

        # For spans up to 365 days, use months (round up)
        year_boundary = 365
        if total_days <= year_boundary:
            months = (total_days + 29) // 30  # ceiling division
            return f"{months} M"

        # Fallback: use the pre-computed maximum
        return DURATION_STR_MAP[bar_size]

    def _execute_chunk(
        self,
        ibapi_contract: Contract,
        chunk: _ChunkSpec,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Fetch a single chunk and handle errors per the design error matrix.

        ``ResearchClient.fetch_historical_data()`` already exhausts its own
        per-code retry budgets (1x for 162, 3x for 321) before raising.
        This method handles the *post-exhaustion* outcomes.

        Returns:
            ``(bars, abort_reason)`` where:

            * ``bars`` is the list of bar dicts (possibly empty) on success,
              or ``None`` if the chunk should be skipped.
            * ``abort_reason`` is:
              - ``None``                  — continue to next chunk.
              - ``"subscription_missing"`` — abort remaining chunks for this
                contract (error 354).
              - ``"network"``              — abort remaining chunks (socket
                error / timeout).
        """
        logger.debug(
            "_execute_chunk: %s end=%r duration=%r bar_size=%r",
            symbol,
            chunk.end_datetime,
            chunk.duration_str,
            chunk.bar_size,
            extra=_DOMAIN,
        )

        try:
            bars: list[dict[str, Any]] = self._client.fetch_historical_data(
                contract=ibapi_contract,
                end_datetime=chunk.end_datetime,
                duration_str=chunk.duration_str,
                bar_size=chunk.bar_size,
                what_to_show="TRADES",
                use_rth=1,
            )
            # Empty list means error 366 (no data) — the client returned []
            # rather than raising.  Record as an expected gap and continue.
            if not bars:
                logger.info(
                    "_execute_chunk: %s — no data for [%s, %s] (error 366 / empty period)",
                    symbol,
                    chunk.chunk_start.isoformat(),
                    chunk.chunk_end.isoformat(),
                    extra=_DOMAIN,
                )
                self._metadata.record_gap(
                    symbol=symbol,
                    sec_type=sec_type,
                    exchange=exchange,
                    currency=currency,
                    bar_size=chunk.bar_size,
                    expected_start=chunk.chunk_start,
                    expected_end=chunk.chunk_end,
                    reason=_GAP_REASON_NO_DATA,
                )
                return [], None

            return bars, None

        except IBKRConnectionError as exc:
            # Network / timeout — fatal for the whole contract, abort.
            # MUST be caught before IBKRError because IBKRConnectionError
            # is a subclass of IBKRError.
            logger.error(
                "_execute_chunk: %s — network/connection error [%s, %s]: %s",
                symbol,
                chunk.chunk_start.isoformat(),
                chunk.chunk_end.isoformat(),
                exc,
                extra=_DOMAIN,
            )
            self._metadata.record_gap(
                symbol=symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                bar_size=chunk.bar_size,
                expected_start=chunk.chunk_start,
                expected_end=chunk.chunk_end,
                reason=_GAP_REASON_NETWORK_ERROR,
            )
            return None, "network"

        except IBKRError as exc:
            if exc.error_code == _ERROR_354_NOT_SUBSCRIBED:
                # Fatal for this contract — mark unsubscribed and abort.
                logger.error(
                    "_execute_chunk: %s/%s — market data not subscribed (354), "
                    "marking subscription_missing and skipping contract",
                    symbol,
                    sec_type,
                    extra=_DOMAIN,
                )
                self._metadata.set_active_status(
                    symbol=symbol,
                    sec_type=sec_type,
                    active=False,
                    status_reason="subscription_missing",
                )
                return None, "subscription_missing"

            # All other IBKRErrors (162/321 exhausted, or other fatal codes):
            # record a gap and continue to the next chunk.
            logger.warning(
                "_execute_chunk: %s — IBKRError code=%d severity=%s for "
                "[%s, %s]; recording server_error gap and continuing",
                symbol,
                exc.error_code,
                exc.severity,
                chunk.chunk_start.isoformat(),
                chunk.chunk_end.isoformat(),
                extra=_DOMAIN,
            )
            self._metadata.record_gap(
                symbol=symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                bar_size=chunk.bar_size,
                expected_start=chunk.chunk_start,
                expected_end=chunk.chunk_end,
                reason=_GAP_REASON_SERVER_ERROR,
            )
            return None, None

    def _pace(self) -> None:
        """Sleep for the mandatory 11-second inter-request pacing delay.

        Called *after* each ``fetch_historical_data()`` call completes,
        except after the last chunk of a contract.

        Per ``ibkr_market_data.md`` §1: the 11-second delay is inserted
        *after* the request completes (i.e., after ``historicalDataEnd``
        fires), not before.
        """
        logger.debug(
            "_pace: sleeping %.1fs for IBKR pacing compliance",
            _PACING_SLEEP_SECONDS,
            extra=_DOMAIN,
        )
        time.sleep(_PACING_SLEEP_SECONDS)

    # ------------------------------------------------------------------
    # Internal utilities
    # ------------------------------------------------------------------

    def _resume_start(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        requested_start: datetime,
    ) -> datetime:
        """Return an effective start date, advancing past any prior download.

        If ``MetadataIndex`` holds a ``last_downloaded_ts`` for this contract
        key that is *later* than *requested_start*, the effective start is set
        to ``last_downloaded_ts + 1 µs`` to avoid re-fetching overlapping bars.

        Args:
            symbol:          Ticker symbol.
            sec_type:        Asset class.
            exchange:        IBKR exchange string.
            currency:        ISO 4217 currency code.
            bar_size:        IBKR bar size string.
            requested_start: The caller-specified start date.

        Returns:
            The effective start datetime (UTC-aware).
        """
        last_ts: datetime | None = self._metadata.get_last_downloaded(
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            bar_size=bar_size,
        )

        if last_ts is not None and last_ts > requested_start:
            effective = last_ts + _RESUME_ADVANCE
            logger.info(
                "_resume_start: %s/%s — advancing start from %s to %s (resuming after last_downloaded=%s)",
                symbol,
                sec_type,
                requested_start.isoformat(),
                effective.isoformat(),
                last_ts.isoformat(),
                extra=_DOMAIN,
            )
            return effective

        return requested_start

    def _compute_download_segments(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        requested_start: datetime,
        requested_end: datetime,
    ) -> list[tuple[datetime, datetime]]:
        """Compute the download segments needed to fill all gaps.

        Checks both ``first_downloaded_ts`` and ``last_downloaded_ts`` in
        ``MetadataIndex`` and returns up to two non-overlapping segments:

        1. **Backward segment** — if *requested_start* is earlier than the
           stored ``first_downloaded_ts``, returns
           ``[requested_start, first_downloaded_ts - 1µs]``.
        2. **Forward segment** — if *requested_end* is later than the stored
           ``last_downloaded_ts``, returns
           ``[last_downloaded_ts + 1µs, requested_end]``.

        When no prior download exists, returns the full
        ``[requested_start, requested_end]`` as a single segment.

        Args:
            symbol:          Ticker symbol.
            sec_type:        Asset class.
            exchange:        IBKR exchange string.
            currency:        ISO 4217 currency code.
            bar_size:        IBKR bar size string.
            requested_start: Caller-specified start date (UTC).
            requested_end:   Caller-specified end date (UTC).

        Returns:
            List of ``(segment_start, segment_end)`` tuples in chronological
            order.  May be empty if the requested range is already fully
            covered.
        """
        first_ts, last_ts = self._metadata.get_download_range(
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            bar_size=bar_size,
        )

        # No prior download — fetch the full requested range.
        if last_ts is None:
            logger.info(
                "_compute_download_segments: %s/%s — no prior download, full range [%s, %s]",
                symbol,
                sec_type,
                requested_start.isoformat(),
                requested_end.isoformat(),
                extra=_DOMAIN,
            )
            return [(requested_start, requested_end)]

        segments: list[tuple[datetime, datetime]] = []

        # Minimum gap worth fetching — anything smaller than one bar period
        # is alignment noise (e.g. requested Jan 1 but first bar is Jan 2
        # because Jan 1 was a holiday).
        min_gap = timedelta(seconds=BAR_PERIOD_SECONDS.get(bar_size, 1))

        # Backward segment: requested_start < first_downloaded_ts
        if first_ts is not None and requested_start < first_ts:
            backward_end = first_ts - _RESUME_ADVANCE
            if (backward_end - requested_start) >= min_gap:
                segments.append((requested_start, backward_end))
                logger.info(
                    "_compute_download_segments: %s/%s — backward gap [%s, %s]",
                    symbol,
                    sec_type,
                    requested_start.isoformat(),
                    backward_end.isoformat(),
                    extra=_DOMAIN,
                )
        elif first_ts is None and requested_start < last_ts:
            # first_downloaded_ts not yet populated (legacy DB).
            # Cannot determine backward boundary — fall back to treating
            # last_ts as the only known marker.  Backward gap is unknown,
            # so we skip it to avoid re-downloading potentially huge ranges.
            logger.info(
                "_compute_download_segments: %s/%s — first_downloaded_ts not set, "
                "cannot determine backward gap (legacy metadata)",
                symbol,
                sec_type,
                extra=_DOMAIN,
            )

        # Forward segment: requested_end > last_downloaded_ts
        if requested_end > last_ts:
            forward_start = last_ts + _RESUME_ADVANCE
            if (requested_end - forward_start) >= min_gap:
                segments.append((forward_start, requested_end))
                logger.info(
                    "_compute_download_segments: %s/%s — forward gap [%s, %s]",
                    symbol,
                    sec_type,
                    forward_start.isoformat(),
                    requested_end.isoformat(),
                    extra=_DOMAIN,
                )

        if not segments:
            logger.info(
                "_compute_download_segments: %s/%s — already fully covered [%s, %s]",
                symbol,
                sec_type,
                requested_start.isoformat(),
                requested_end.isoformat(),
                extra=_DOMAIN,
            )

        return segments

    @staticmethod
    def _get_exchange(spec: ContractSpec) -> str:
        """Extract the IBKR exchange string from any ContractSpec type.

        EquitySpec exposes ``exchange`` directly.  OptionSpec and FutureSpec
        also expose ``exchange``.  This helper provides a single call-site
        rather than scattering ``isinstance`` checks at every caller.

        Args:
            spec: Any validated ContractSpec instance.

        Returns:
            The ``exchange`` field value.
        """
        return spec.exchange

    @staticmethod
    def _build_dataframe(bars: list[dict[str, Any]]) -> pd.DataFrame:
        """Convert a flat list of bar dicts to a canonical UTC DataFrame.

        Deduplicates on timestamp (keeping the bar from the *later* chunk,
        i.e., the last occurrence after concat — Property 6), sorts ascending,
        and ensures the index is a UTC-aware ``DatetimeIndex``.

        Only the six canonical columns (open, high, low, close, volume) are
        retained.  Extra fields returned by ``ResearchClient`` (e.g. ``wap``,
        ``bar_count``) are intentionally discarded here so that
        ``ParquetStore._validate_schema()`` never sees non-canonical columns.

        Args:
            bars: Non-empty list of bar dicts that must contain at minimum the
                  keys: ``timestamp``, ``open``, ``high``, ``low``, ``close``,
                  ``volume``.

        Returns:
            Canonical :class:`~pandas.DataFrame` ready for ``ParquetStore.write()``.
        """
        df = pd.DataFrame(bars)

        # Ensure timestamp is a UTC-aware DatetimeIndex.
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
        df = df.set_index("timestamp")

        # Select and cast exactly the six canonical OHLCV columns.
        # Any extra fields (wap, bar_count, etc.) are dropped here.
        ohlcv_cols: tuple[str, ...] = ("open", "high", "low", "close", "volume")
        df = df[list(ohlcv_cols)].copy()
        for col in ohlcv_cols:
            df[col] = df[col].astype("float64")

        # Deduplicate — keep last occurrence (later chunk wins) then sort.
        df = df[~df.index.duplicated(keep="last")]
        return df.sort_index()
