# Feature: live-market-data-feed-bar-aggregator
# Task 6.1: GapFillCoordinator — reconnection gap-fill with pacing and chunking
"""Reconnection gap-fill coordinator with 11-second pacing and chunking.

After a TWS disconnection and reconnection, the ``GapFillCoordinator``
identifies gaps in the live bar cache and fills them via
``reqHistoricalData`` calls to the gateway.  Contracts are processed
sequentially in alphabetical order by symbol.  Requests are paced with
``await asyncio.sleep(11)`` between successive calls (``data_pipeline.md``
§1) and capped at 6 concurrent requests via ``asyncio.Semaphore``
(``data_pipeline.md`` §1).

Error handling follows ``IBKR_ERROR_POLICIES``:
  - Code 162 (pacing violation): wait 60s, retry once.
  - Code 321 (server validation): wait 30s, retry up to 3.
  - Code 366 (no data found): record as expected gap, continue.
  - Fatal codes: log CRITICAL, mark contract failed, proceed.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from src.core.const import DURATION_STR_MAP, MAX_DURATION_MAP
from src.core.errors import IBKR_ERROR_POLICIES


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.core.context import LiveContext

__all__: list[str] = ["GapFillCoordinator", "GapFillRequest", "GapFillResult"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Maximum concurrent reqHistoricalData requests per data_pipeline.md §1
_MAX_CONCURRENT_REQUESTS: int = 6

# Pacing delay between successive requests per data_pipeline.md §1
_PACING_SECONDS: float = 11.0

# IBKR error code for "no data found" (informational, expected gap)
_ERROR_CODE_NO_DATA: int = 366

# Time unit boundaries for duration string formatting
_SECONDS_PER_DAY: int = 86400
_DAYS_PER_WEEK: int = 7


@dataclass(frozen=True)
class GapFillRequest:
    """Lightweight input for gap-fill.

    Decouples ``GapFillCoordinator`` from ``FeedManager``'s internal
    ``_FeedSubscription`` type.
    """

    con_id: int
    symbol: str
    contract: Any
    last_bar_timestamp: datetime | None
    """``None`` if no bars in cache (full history needed)."""


@dataclass(frozen=True)
class GapFillResult:
    """Summary of a gap-fill operation."""

    total_contracts: int
    succeeded: int
    failed: int
    failed_contracts: list[str] = field(default_factory=list)
    """Symbols that failed gap-fill after exhausting retries."""
    elapsed_seconds: float = 0.0


class GapFillCoordinator:
    """Reconnection gap-fill with pacing and chunking.

    Processes all subscribed contracts sequentially (alphabetical by symbol)
    with 11-second pacing between ``reqHistoricalData`` calls.

    Parameters
    ----------
    gateway : Any
        Duck-typed gateway instance with ``request_historical_data()`` method.
        Injected — no import from ``src/gateway/``.
    context : LiveContext
        Provides ``config`` and ``request_id_dispenser``.
    base_bar_interval : str
        From ``config.data.base_bar_interval`` (e.g. ``"5 mins"``).
    """

    def __init__(
        self,
        gateway: Any,
        context: LiveContext,
        base_bar_interval: str,
    ) -> None:
        self._gateway = gateway
        self._context = context
        self._base_bar_interval = base_bar_interval
        self._semaphore = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)

        # Per-request buffers keyed by req_id
        self._bar_buffers: dict[int, list[dict[str, Any]]] = {}
        self._completion_events: dict[int, asyncio.Event] = {}
        self._error_events: dict[int, dict[str, Any]] = {}

    # ── Public API ──────────────────────────────────────────────────────

    async def fill_gaps(
        self,
        requests: list[GapFillRequest],
        on_bars_recovered: Callable[[int, list[dict[str, Any]]], Awaitable[None]],
    ) -> GapFillResult:
        """Fill gaps for all subscribed contracts after reconnection.

        Processes contracts in alphabetical order by symbol (Req 7.11).
        Blocks until all contracts have been attempted (Req 7.8).
        """
        start_time = time.monotonic()
        sorted_requests = sorted(requests, key=lambda r: r.symbol)

        succeeded = 0
        failed = 0
        failed_contracts: list[str] = []

        gap_end = datetime.now(tz=UTC)

        for req in sorted_requests:
            gap_start = req.last_bar_timestamp
            if gap_start is None:
                # No bars in cache — use a default lookback of one max duration
                max_dur = MAX_DURATION_MAP.get(self._base_bar_interval, timedelta(weeks=1))
                gap_start = gap_end - max_dur

            ok = await self._fill_single_contract(
                con_id=req.con_id,
                symbol=req.symbol,
                contract=req.contract,
                gap_start=gap_start,
                gap_end=gap_end,
                on_bars_recovered=on_bars_recovered,
            )

            if ok:
                succeeded += 1
            else:
                failed += 1
                failed_contracts.append(req.symbol)

        elapsed = time.monotonic() - start_time

        result = GapFillResult(
            total_contracts=len(sorted_requests),
            succeeded=succeeded,
            failed=failed,
            failed_contracts=failed_contracts,
            elapsed_seconds=elapsed,
        )

        logger.info(
            "Gap-fill complete: total=%d succeeded=%d failed=%d elapsed=%.1fs%s",
            result.total_contracts,
            result.succeeded,
            result.failed,
            result.elapsed_seconds,
            f" failed_contracts={result.failed_contracts}" if result.failed_contracts else "",
            extra=_DOMAIN,
        )

        return result

    # ── Event handlers (called by FeedManager from event loop) ──────────

    def on_historical_data(self, event: dict[str, Any]) -> None:
        """Receive a ``historical_data`` event and buffer the bar."""
        req_id = event.get("req_id")
        if req_id is None or req_id not in self._bar_buffers:
            return

        bar_data = event.get("bar")
        if bar_data is not None:
            self._bar_buffers[req_id].append(bar_data)

    def on_historical_data_end(self, event: dict[str, Any]) -> None:
        """Receive a ``historical_data_end`` event and signal completion."""
        req_id = event.get("req_id")
        if req_id is None or req_id not in self._completion_events:
            return

        self._completion_events[req_id].set()

    def on_error(self, event: dict[str, Any]) -> None:
        """Receive an error event for a gap-fill request and store it."""
        req_id = event.get("req_id")
        if req_id is None or req_id not in self._completion_events:
            return

        self._error_events[req_id] = event
        # Signal completion so _request_chunk can wake up and handle the error
        self._completion_events[req_id].set()

    # ── Internal ────────────────────────────────────────────────────────

    async def _fill_single_contract(
        self,
        con_id: int,
        symbol: str,
        contract: Any,
        gap_start: datetime,
        gap_end: datetime,
        on_bars_recovered: Callable[[int, list[dict[str, Any]]], Awaitable[None]],
    ) -> bool:
        """Gap-fill for one contract.  Chunks if gap exceeds max duration.

        Returns True on success, False on failure (after exhausting retries).
        """
        max_duration = MAX_DURATION_MAP.get(self._base_bar_interval)
        duration_str = DURATION_STR_MAP.get(self._base_bar_interval)

        if max_duration is None or duration_str is None:
            logger.critical(
                "No MAX_DURATION_MAP/DURATION_STR_MAP entry for base interval %r — cannot gap-fill %s (conId=%d)",
                self._base_bar_interval,
                symbol,
                con_id,
                extra=_DOMAIN,
            )
            return False

        gap_duration = gap_end - gap_start
        if gap_duration <= timedelta(0):
            logger.info(
                "No gap for %s (conId=%d): gap_start=%s >= gap_end=%s",
                symbol,
                con_id,
                gap_start,
                gap_end,
                extra=_DOMAIN,
            )
            return True

        # Compute chunks walking backwards from gap_end
        chunks = self._compute_chunks(gap_start, gap_end, max_duration)

        all_recovered_bars: list[dict[str, Any]] = []
        chunk_failed = False

        for chunk_end, chunk_dur_str in chunks:
            async with self._semaphore:
                bars = await self._request_chunk_with_retries(
                    contract=contract,
                    end_dt=self._format_end_dt(chunk_end),
                    duration_str=chunk_dur_str,
                    symbol=symbol,
                    con_id=con_id,
                )

                if bars is None:
                    # Exhausted retries for this chunk
                    chunk_failed = True
                    break

                all_recovered_bars.extend(bars)

            # Pacing: 11-second delay between requests (Req 7.3)
            logger.debug("Pacing: sleeping %.1fs for IBKR compliance", _PACING_SECONDS, extra=_DOMAIN)
            await asyncio.sleep(_PACING_SECONDS)

        if chunk_failed:
            logger.critical(
                "Gap-fill FAILED for %s (conId=%d) after exhausting retries",
                symbol,
                con_id,
                extra=_DOMAIN,
            )
            return False

        # Sort recovered bars by date and deliver to callback
        all_recovered_bars.sort(key=lambda b: b.get("date", ""))

        await on_bars_recovered(con_id, all_recovered_bars)

        return True

    async def _request_chunk_with_retries(
        self,
        contract: Any,
        end_dt: str,
        duration_str: str,
        symbol: str,
        con_id: int,
    ) -> list[dict[str, Any]] | None:
        """Issue one reqHistoricalData call with retry logic per IBKR_ERROR_POLICIES.

        Returns the collected bar list, or None if all retries exhausted.
        """
        # Determine max retries from the most common transient codes
        max_attempts = 4  # 1 initial + 3 retries (code 321 max)

        for attempt in range(max_attempts):
            req_id = self._context.request_id_dispenser.next()

            # Set up buffers for this request
            self._bar_buffers[req_id] = []
            self._completion_events[req_id] = asyncio.Event()
            self._error_events.pop(req_id, None)

            try:
                await self._gateway.request_historical_data(
                    req_id=req_id,
                    contract=contract,
                    end_date_time=end_dt,
                    duration_str=duration_str,
                    bar_size_setting=self._base_bar_interval,
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )

                # Wait for completion or error
                await self._completion_events[req_id].wait()

                # Check for error
                error_event = self._error_events.get(req_id)
                if error_event is not None:
                    error_code = error_event.get("error_code", 0)
                    error_string = error_event.get("error_string", "")

                    policy = IBKR_ERROR_POLICIES.get(error_code)
                    if policy is not None and policy.severity == "informational" and error_code == _ERROR_CODE_NO_DATA:
                        # Code 366: no data found — expected gap, return empty
                        logger.info(
                            "No data for %s (conId=%d) chunk ending %s: %s — recording as expected gap",
                            symbol,
                            con_id,
                            end_dt,
                            error_string,
                            extra=_DOMAIN,
                        )
                        return []

                    if policy is not None and policy.severity == "transient":
                        if attempt < policy.max_retries:
                            logger.warning(
                                "Transient error %d for %s (conId=%d): %s — retrying in %.0fs (attempt %d/%d)",
                                error_code,
                                symbol,
                                con_id,
                                error_string,
                                policy.backoff_seconds,
                                attempt + 1,
                                policy.max_retries,
                                extra=_DOMAIN,
                            )
                            await asyncio.sleep(policy.backoff_seconds)
                            continue
                        # Exhausted retries for this transient code
                        logger.critical(
                            "Transient error %d for %s (conId=%d) exhausted %d retries: %s",
                            error_code,
                            symbol,
                            con_id,
                            policy.max_retries,
                            error_string,
                            extra=_DOMAIN,
                        )
                        return None

                    # Fatal or unknown error
                    logger.critical(
                        "Fatal error %d for %s (conId=%d): %s — marking contract failed",
                        error_code,
                        symbol,
                        con_id,
                        error_string,
                        extra=_DOMAIN,
                    )
                    return None

                # Success — return collected bars
                return list(self._bar_buffers[req_id])

            finally:
                # Clean up request state
                self._bar_buffers.pop(req_id, None)
                self._completion_events.pop(req_id, None)
                self._error_events.pop(req_id, None)

        return None

    def _compute_chunks(
        self,
        gap_start: datetime,
        gap_end: datetime,
        max_duration: timedelta,
    ) -> list[tuple[datetime, str]]:
        """Compute chunk (end_dt, duration_str) pairs walking backwards from gap_end.

        Each chunk covers at most ``max_duration``.  The final (earliest) chunk's
        start is clamped to ``gap_start``.

        Returns a list in reverse chronological order (most recent first), which
        is the order they should be requested in.
        """
        duration_str = DURATION_STR_MAP.get(self._base_bar_interval, "1 W")
        chunks: list[tuple[datetime, str]] = []

        current_end = gap_end
        while current_end > gap_start:
            chunk_start = max(current_end - max_duration, gap_start)
            chunk_seconds = (current_end - chunk_start).total_seconds()

            if chunk_seconds <= 0:
                break

            # For the last (earliest) chunk, compute a tighter duration string
            # if it's smaller than the max
            if chunk_start == gap_start and (current_end - chunk_start) < max_duration:
                tight_dur_str = self._seconds_to_duration_str(chunk_seconds)
            else:
                tight_dur_str = duration_str

            chunks.append((current_end, tight_dur_str))
            current_end = chunk_start

        return chunks

    @staticmethod
    def _seconds_to_duration_str(seconds: float) -> str:
        """Convert a duration in seconds to an IBKR-compatible durationStr.

        Uses the most compact representation:
          - < 86400s: "{N} S"
          - < 7 days: "{N} D" (rounded up)
          - otherwise: "{N} W" (rounded up)
        """
        if seconds <= 0:
            return "1 S"

        total_seconds = math.ceil(seconds)

        if total_seconds < _SECONDS_PER_DAY:
            return f"{total_seconds} S"

        days = math.ceil(total_seconds / _SECONDS_PER_DAY)
        if days <= _DAYS_PER_WEEK:
            return f"{days} D"

        weeks = math.ceil(days / 7)
        return f"{weeks} W"

    @staticmethod
    def _format_end_dt(dt: datetime) -> str:
        """Format a datetime as IBKR endDateTime string: ``YYYYMMDD HH:mm:ss UTC``."""
        return dt.strftime("%Y%m%d %H:%M:%S") + " UTC"
