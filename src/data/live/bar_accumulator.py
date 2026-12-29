# Feature: live-market-data-feed-bar-aggregator
# Task 3.1: BarAccumulator — tick-to-bar construction with wall-clock timers
"""Tick-to-bar construction with wall-clock aligned timers and placeholder generation.

Builds OHLCV bars from streaming ``tickPrice`` (LAST=4) and ``tickSize``
(LAST_SIZE=5) events for a single contract at the configured base bar
interval.  Accessed only from the asyncio thread — no locking required.

The wall-clock timer chain fires at clock-rounded bar period boundaries
(e.g., :00, :05, :10 for 5-min bars) regardless of tick arrival.  When
zero ticks are received during a bar period, a synthetic placeholder bar
is emitted with OHLC equal to the previous bar's close and volume of 0.0.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable

__all__: list[str] = ["TICK_TYPE_LAST", "TICK_TYPE_LAST_SIZE", "BarAccumulator"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# IBKR tick type constants (from ibapi TickType enum)
TICK_TYPE_LAST: int = 4
"""tickPrice tick_type for LAST trade price."""

TICK_TYPE_LAST_SIZE: int = 5
"""tickSize tick_type for LAST trade size."""


class BarAccumulator:
    """Tick-to-bar construction with wall-clock timers.

    Accessed only from the asyncio thread — no locking required.

    Parameters
    ----------
    con_id : int
        IBKR conId for this contract.
    symbol : str
        Human-readable symbol for logging.
    bar_period_seconds : int
        Bar period from ``BAR_PERIOD_SECONDS[config.data.base_bar_interval]``.
        Supports periods as low as 60 seconds (Req 2.3).
    on_bar_completed : Callable[[int, dict[str, Any]], None]
        Callback invoked with ``(con_id, bar_dict)`` when a bar completes.
    loop : asyncio.AbstractEventLoop
        Event loop for scheduling wall-clock timers.  Callers should obtain
        this via ``asyncio.get_running_loop()``.
    allow_outside_rth : bool
        If ``False``, suppress placeholder generation outside RTH.
    is_within_rth : Callable[[int, datetime], bool] | None
        RTH check function from FeedManager.  Required if
        ``allow_outside_rth`` is ``False``.
    """

    # ── Constructor ──────────────────────────────────────────────────────

    def __init__(
        self,
        con_id: int,
        symbol: str,
        bar_period_seconds: int,
        on_bar_completed: Callable[[int, dict[str, Any]], None],
        loop: asyncio.AbstractEventLoop,
        *,
        allow_outside_rth: bool = False,
        is_within_rth: Callable[[int, datetime], bool] | None = None,
    ) -> None:
        self._con_id = con_id
        self._symbol = symbol
        self._bar_period_seconds = bar_period_seconds
        self._on_bar_completed = on_bar_completed
        self._loop = loop
        self._allow_outside_rth = allow_outside_rth
        self._is_within_rth = is_within_rth

        # In-progress bar accumulation state
        self._open: float = 0.0
        self._high: float = 0.0
        self._low: float = 0.0
        self._close: float = 0.0
        self._volume: float = 0.0
        self._has_ticks: bool = False

        # Timer state
        self._timer_handle: asyncio.TimerHandle | None = None
        self._current_bar_timestamp: datetime | None = None
        self._paused: bool = False
        self._started: bool = False

        # Last completed bar (for placeholder OHLC source)
        self._last_completed_bar: dict[str, Any] | None = None

    # ── Tick ingestion ──────────────────────────────────────────────────

    def on_tick_price(self, price: float, utc_now: datetime) -> None:  # noqa: ARG002
        """Process a LAST (4) tick price.

        Guards against non-finite prices (NaN, Inf) and prices <= 0.0
        with WARNING log + discard.  Defense-in-depth per NFR-3.
        """
        if not math.isfinite(price) or price <= 0.0:
            logger.warning(
                "Discarding invalid tick price %.6f for %s (conId=%d)",
                price,
                self._symbol,
                self._con_id,
                extra=_DOMAIN,
            )
            return

        if self._paused:
            return

        if not self._has_ticks:
            # First tick in this bar period — set open
            self._open = price
            self._high = price
            self._low = price
            self._has_ticks = True
        else:
            self._high = max(self._high, price)
            self._low = min(self._low, price)

        self._close = price

    def on_tick_size(self, size: float) -> None:
        """Process a LAST_SIZE (5) tick size.

        Guards against non-finite sizes (NaN, Inf) and sizes < 0.0
        with WARNING log + discard.  Defense-in-depth per NFR-3.
        """
        if not math.isfinite(size) or size < 0.0:
            logger.warning(
                "Discarding invalid tick size %.6f for %s (conId=%d)",
                size,
                self._symbol,
                self._con_id,
                extra=_DOMAIN,
            )
            return

        if self._paused:
            return

        self._volume += size

    # ── Timer management ────────────────────────────────────────────────

    def start(self) -> None:
        """Start the wall-clock timer chain.

        Computes offset to the next bar period boundary (clock-rounded
        alignment from midnight UTC), schedules the first ``call_later``.
        """
        if self._started:
            return

        self._started = True
        self._paused = False

        utc_now = datetime.now(tz=UTC)

        delay = self._seconds_to_next_boundary(utc_now)

        # Compute the current bar period's open timestamp
        self._current_bar_timestamp = self._compute_bar_open(utc_now)

        self._timer_handle = self._loop.call_later(delay, self._on_timer_fire)

    def stop(self) -> None:
        """Cancel the timer and flush any partial bar (Req 2.13)."""
        self._cancel_timer()
        self._started = False

        # Flush partial bar if ticks received
        if self._has_ticks and self._current_bar_timestamp is not None:
            self._emit_bar(synthetic=False)

        self._reset_bar_state()

    def pause(self) -> None:
        """Halt bar accumulation (reconnection).  Cancel timer, preserve state."""
        self._paused = True
        self._cancel_timer()

    def resume(self) -> None:
        """Resume after gap-fill.  Reset in-progress bar, restart timer."""
        self._paused = False
        self._reset_bar_state()

        if self._started:
            # Restart timer chain from current position
            utc_now = datetime.now(tz=UTC)
            delay = self._seconds_to_next_boundary(utc_now)
            self._current_bar_timestamp = self._compute_bar_open(utc_now)
            self._timer_handle = self._loop.call_later(delay, self._on_timer_fire)

    # ── Properties ──────────────────────────────────────────────────────

    @property
    def last_completed_bar(self) -> dict[str, Any] | None:
        """Most recently emitted bar, for placeholder OHLC source."""
        return self._last_completed_bar

    @property
    def has_previous_bar(self) -> bool:
        """Whether at least one bar has been emitted (for placeholder eligibility)."""
        return self._last_completed_bar is not None

    # ── Internal ────────────────────────────────────────────────────────

    def _on_timer_fire(self) -> None:
        """Wall-clock timer callback.

        1. If ticks received: emit completed bar (synthetic=False).
        2. If no ticks and previous bar exists and within RTH: emit
           placeholder (OHLC=prev close, volume=0.0, synthetic=True).
        3. If no ticks and no previous bar (first bar): skip, log WARNING.
        4. Reset in-progress state.
        5. Schedule next timer via call_later(bar_period_seconds).
        """
        if self._paused:
            return

        if self._current_bar_timestamp is not None:
            if self._has_ticks:
                # Case 1: real bar with tick data
                self._emit_bar(synthetic=False)
            elif self._last_completed_bar is not None:
                # Case 2: zero ticks — check if placeholder should be emitted
                if self._should_emit_placeholder():
                    prev_close = self._last_completed_bar["close"]
                    self._open = prev_close
                    self._high = prev_close
                    self._low = prev_close
                    self._close = prev_close
                    self._volume = 0.0
                    self._emit_bar(synthetic=True)
            else:
                # Case 3: no previous bar — skip placeholder
                logger.warning(
                    "No previous bar for %s (conId=%d) — skipping placeholder at %s",
                    self._symbol,
                    self._con_id,
                    self._current_bar_timestamp,
                    extra=_DOMAIN,
                )

        # Reset and schedule next
        self._reset_bar_state()

        # Advance bar timestamp to next boundary
        if self._current_bar_timestamp is not None:
            self._current_bar_timestamp = self._current_bar_timestamp + timedelta(seconds=self._bar_period_seconds)
        else:
            # Compute from current wall clock
            utc_now = datetime.now(tz=UTC)
            self._current_bar_timestamp = self._compute_bar_open(utc_now)

        # Schedule next timer at fixed interval
        self._timer_handle = self._loop.call_later(
            float(self._bar_period_seconds),
            self._on_timer_fire,
        )

    def _emit_bar(self, *, synthetic: bool) -> None:
        """Build and emit a bar dict, with OHLCV invariant checks."""
        if self._current_bar_timestamp is None:
            logger.critical(
                "Bar timestamp is None for %s (con_id=%d) — discarding bar",
                self._symbol,
                self._con_id,
                extra=_DOMAIN,
            )
            return

        bar: dict[str, Any] = {
            "type": "bar",
            "con_id": self._con_id,
            "symbol": self._symbol,
            "timeframe": "",  # Set by FeedManager based on base_bar_interval
            "timestamp": self._current_bar_timestamp,
            "open": self._open,
            "high": self._high,
            "low": self._low,
            "close": self._close,
            "volume": self._volume,
            "synthetic": synthetic,
        }

        # OHLCV invariant checks (defense-in-depth — survive python -O)
        if bar["high"] < max(bar["open"], bar["close"]):
            logger.critical(
                "Bar OHLCV invariant violated: high < max(open, close) for %s at %s",
                self._symbol,
                bar["timestamp"],
                extra=_DOMAIN,
            )
            return
        if bar["low"] > min(bar["open"], bar["close"]):
            logger.critical(
                "Bar OHLCV invariant violated: low > min(open, close) for %s at %s",
                self._symbol,
                bar["timestamp"],
                extra=_DOMAIN,
            )
            return
        if bar["volume"] < 0.0:
            logger.critical(
                "Bar OHLCV invariant violated: volume negative (%s) for %s at %s",
                bar["volume"],
                self._symbol,
                bar["timestamp"],
                extra=_DOMAIN,
            )
            return
        if bar["timestamp"].tzinfo is None:
            logger.critical(
                "Bar timestamp not UTC-aware for %s at %s",
                self._symbol,
                bar["timestamp"],
                extra=_DOMAIN,
            )
            return

        if synthetic:
            logger.debug(
                "Synthetic bar generated for %s at %s",
                self._symbol,
                self._current_bar_timestamp,
                extra=_DOMAIN,
            )

        self._last_completed_bar = bar
        self._on_bar_completed(self._con_id, bar)

    def _should_emit_placeholder(self) -> bool:
        """Determine whether a synthetic placeholder bar should be emitted.

        Returns False outside RTH when ``allow_outside_rth`` is False.
        """
        if self._allow_outside_rth:
            return True

        if self._is_within_rth is None:
            # No RTH check function provided — conservative: no placeholder
            return False

        utc_now = datetime.now(tz=UTC)
        return self._is_within_rth(self._con_id, utc_now)

    def _compute_bar_open(self, utc_now: datetime) -> datetime:
        """Compute the bar period open timestamp aligned to midnight UTC.

        Bar timestamps align to clock-rounded boundaries: for a 300-second
        (5-min) period, boundaries are at :00, :05, :10, etc.
        """
        midnight_seconds = utc_now.hour * 3600 + utc_now.minute * 60 + utc_now.second
        period_start_seconds = (midnight_seconds // self._bar_period_seconds) * self._bar_period_seconds
        return utc_now.replace(
            hour=period_start_seconds // 3600,
            minute=(period_start_seconds % 3600) // 60,
            second=period_start_seconds % 60,
            microsecond=0,
        )

    def _seconds_to_next_boundary(self, utc_now: datetime) -> float:
        """Compute seconds from ``utc_now`` to the next bar boundary."""
        midnight_seconds = utc_now.hour * 3600 + utc_now.minute * 60 + utc_now.second + utc_now.microsecond / 1_000_000
        elapsed_in_period = midnight_seconds % self._bar_period_seconds
        if elapsed_in_period == 0.0:
            # Exactly on boundary — next fire is one full period away
            return float(self._bar_period_seconds)
        return float(self._bar_period_seconds) - elapsed_in_period

    def _reset_bar_state(self) -> None:
        """Reset in-progress bar accumulation state."""
        self._open = 0.0
        self._high = 0.0
        self._low = 0.0
        self._close = 0.0
        self._volume = 0.0
        self._has_ticks = False

    def _cancel_timer(self) -> None:
        """Cancel the pending timer handle if active."""
        if self._timer_handle is not None:
            self._timer_handle.cancel()
            self._timer_handle = None
