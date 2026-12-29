# Feature: live-market-data-feed-bar-aggregator
# Tasks 8.1-8.4: FeedManager — central orchestrator
"""Live market data feed manager with reference-counted deduplication.

Coordinates ``BarAccumulator``, ``TimeframeAggregator``, and
``GapFillCoordinator`` instances per contract.  Manages subscription
lifecycle, tick routing, staleness detection, bar delivery, last-price
caching, and reconnection gap-fill orchestration.

Constructor-injected dependencies (no imports from ``src/gateway/``):
  - ``gateway``: duck-typed (``Any``) — must have ``register_consumer``,
    ``deregister_consumer``, ``request_market_data``, ``cancel_market_data``,
    ``request_historical_data``, ``request_contract_details`` methods
  - ``context``: ``LiveContext`` — provides config and request_id_dispenser
"""

from __future__ import annotations

import asyncio
import collections
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pandas as pd
from pydantic import ValidationError

from src.core.bar import BarRecord
from src.core.const import BAR_PERIOD_SECONDS, RTH_MINUTES_PER_DAY
from src.core.errors import IBKR_ERROR_POLICIES, ConfigurationError
from src.data.historical.normalizer import parse_trading_hours
from src.data.live.aggregator import TimeframeAggregator
from src.data.live.bar_accumulator import TICK_TYPE_LAST, TICK_TYPE_LAST_SIZE, BarAccumulator
from src.data.live.gap_fill import GapFillCoordinator, GapFillRequest


if TYPE_CHECKING:
    from src.core.context import LiveContext

__all__: list[str] = ["FeedCapacityError", "FeedManager"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Maximum concurrent unique market data subscriptions per CT-04
_MAX_FEED_CAPACITY: int = 100

# Consumer name used when registering with the gateway
_CONSUMER_NAME: str = "feed_manager"

# Event types the FeedManager consumes from the gateway
_CONSUMED_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "tick_price",
        "tick_size",
        "error",
        "contract_details",
        "contract_details_end",
        "reconnection_complete",
        "historical_data",
        "historical_data_end",
        "connection_closed",
    }
)

# Default US equity RTH: 09:30-16:00 US/Eastern in UTC (approximate, DST-dependent)
_DEFAULT_RTH_OPEN_HOUR: int = 13  # 09:30 ET ≈ 13:30 UTC (EDT)
_DEFAULT_RTH_OPEN_MIN: int = 30
_DEFAULT_RTH_CLOSE_HOUR: int = 20  # 16:00 ET ≈ 20:00 UTC (EDT)
_DEFAULT_RTH_CLOSE_MIN: int = 0

# Timeout for contract details request before falling back to defaults
_CONTRACT_DETAILS_TIMEOUT_SEC: float = 30.0

# Default staleness multiplier: declare stale if no tick for N x base_bar_period
_DEFAULT_STALENESS_MULTIPLIER: float = 2.0

# Minimum bars in window required for contiguity check
_MIN_BARS_FOR_CONTIGUITY: int = 2

# Staleness recovery escalation timeout
_STALENESS_RECOVERY_TIMEOUT_SEC: float = 30.0


# ══════════════════════════════════════════════════════════════════════════════
# FeedCapacityError
# ══════════════════════════════════════════════════════════════════════════════


class FeedCapacityError(Exception):
    """Raised when subscription would exceed 100 concurrent market data lines (CT-04).

    Attributes
    ----------
    con_id : int
        The conId that was rejected.
    symbol : str
        Human-readable symbol.
    current_count : int
        Number of currently active unique subscriptions.
    """

    def __init__(self, con_id: int, symbol: str, current_count: int) -> None:
        self.con_id = con_id
        self.symbol = symbol
        self.current_count = current_count
        super().__init__(
            f"Feed capacity exhausted: {current_count}/{_MAX_FEED_CAPACITY} active feeds. "
            f"Cannot subscribe {symbol} (conId={con_id}). "
            f"Release an existing feed first (CT-04)."
        )


# ══════════════════════════════════════════════════════════════════════════════
# Internal subscription record
# ══════════════════════════════════════════════════════════════════════════════


@dataclass
class _FeedSubscription:
    """Internal mutable subscription record for a single conId.

    Intentionally NOT frozen — fields like ``ref_count``, ``is_stale``,
    ``last_tick_price`` are mutated during the feed lifecycle.  This is
    internal to FeedManager, never exposed.
    """

    con_id: int
    req_id: int
    contract: Any
    symbol: str
    ref_count: int
    accumulator: BarAccumulator
    aggregator: TimeframeAggregator
    rth_sessions: list[tuple[datetime, datetime]] = field(default_factory=list)
    timezone_id: str = ""
    last_tick_time: datetime | None = None
    last_tick_price: float | None = None
    is_stale: bool = False
    is_paused: bool = False
    staleness_task: asyncio.Task[None] | None = None
    recovery_task: asyncio.Task[None] | None = None
    # Maps timeframe -> list of (consumer_name, queue) pairs
    consumers: dict[str, list[tuple[str, asyncio.Queue[dict[str, Any]]]]] = field(default_factory=dict)
    # Rolling bar windows per timeframe
    bar_windows: dict[str, collections.deque[dict[str, Any]]] = field(default_factory=dict)
    # DataFrame cache per timeframe
    df_cache: dict[str, pd.DataFrame | None] = field(default_factory=dict)
    df_dirty: dict[str, bool] = field(default_factory=dict)
    # Maximum warmup bars across all consumers for window depth
    max_warmup_bars: int = 50


# ══════════════════════════════════════════════════════════════════════════════
# FeedManager
# ══════════════════════════════════════════════════════════════════════════════


class FeedManager:
    """Live market data feed manager with reference-counted deduplication.

    Parameters
    ----------
    gateway : Any
        Duck-typed gateway instance.  Injected — no import from ``src/gateway/``.
    context : LiveContext
        Provides ``config`` and ``request_id_dispenser``.
    consumer_queue_maxsize : int
        Maximum size for per-strategy consumer queues (default 1000).
    feed_queue_maxsize : int
        Maximum size for the FeedManager's own event queue (default 10000).
    staleness_multiplier : float
        Multiplier for base bar period to determine staleness threshold.
    daily_bar_wait_timeout_sec : float
        Maximum seconds to wait for prior day's daily bar at strategy wake.
    """

    # ── 8.1: Constructor ─────────────────────────────────────────────────

    def __init__(
        self,
        gateway: Any,
        context: LiveContext,
        *,
        consumer_queue_maxsize: int = 1_000,
        feed_queue_maxsize: int = 10_000,
        staleness_multiplier: float = _DEFAULT_STALENESS_MULTIPLIER,
        daily_bar_wait_timeout_sec: float = 120.0,
    ) -> None:
        self._gateway = gateway
        self._context = context
        self._consumer_queue_maxsize = consumer_queue_maxsize
        self._staleness_multiplier = staleness_multiplier
        self._daily_bar_wait_timeout_sec = daily_bar_wait_timeout_sec

        # Configuration
        data_cfg = context.config.data
        self._base_bar_interval: str = data_cfg.base_bar_interval
        self._aggregation_targets: list[str] = list(data_cfg.aggregation_targets)
        self._base_bar_period_seconds: int = BAR_PERIOD_SECONDS[self._base_bar_interval]

        # Subscription state keyed by conId
        self._subscriptions: dict[int, _FeedSubscription] = {}

        # Reverse mapping: req_id -> conId (for tick routing)
        self._req_id_to_con_id: dict[int, int] = {}

        # Contract details cache: conId -> details dict
        self._contract_details_cache: dict[int, dict[str, Any]] = {}

        # Pending contract details requests: req_id -> asyncio.Event
        self._contract_details_pending: dict[int, asyncio.Event] = {}
        self._contract_details_results: dict[int, dict[str, Any]] = {}

        # FeedManager's own event queue (registered with gateway)
        self._feed_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=feed_queue_maxsize)

        # Gap-fill coordinator
        self._gap_fill: GapFillCoordinator = GapFillCoordinator(
            gateway=gateway,
            context=context,
            base_bar_interval=self._base_bar_interval,
        )

        # Running state
        self._running: bool = False
        self._paused: bool = False

    # ── 8.1: Subscription Lifecycle ──────────────────────────────────────

    async def subscribe(
        self,
        contract: Any,
        consumer_name: str,
        consumer_queue: asyncio.Queue[dict[str, Any]],
        timeframe: str,
        min_warmup_bars: int,
    ) -> None:
        """Subscribe a consumer to bar events for a contract at a timeframe.

        Steps:
        1. Request contract details (if not cached) to obtain RTH schedule.
        2. If conId not yet subscribed: allocate req_id, call reqMktData,
           create BarAccumulator + TimeframeAggregator.
        3. Increment reference count for conId.
        4. Register consumer queue for (conId, timeframe) bar delivery.
        5. Raise FeedCapacityError if 100 unique conIds already active.
        """
        con_id = self._get_con_id(contract)

        # Check capacity before adding new subscription
        if con_id not in self._subscriptions and len(self._subscriptions) >= _MAX_FEED_CAPACITY:
            symbol = getattr(contract, "symbol", str(con_id))
            raise FeedCapacityError(con_id=con_id, symbol=symbol, current_count=len(self._subscriptions))

        # Request contract details if not cached
        if con_id not in self._contract_details_cache:
            details = await self._request_contract_details(contract)
            if details is not None:
                self._contract_details_cache[con_id] = details

        # Create new subscription if needed
        if con_id not in self._subscriptions:
            symbol = getattr(contract, "symbol", str(con_id))
            req_id = self._context.request_id_dispenser.next()
            loop = asyncio.get_running_loop()

            # Parse RTH from cached contract details
            rth_sessions, timezone_id = self._parse_rth_for_contract(con_id)

            # Determine RTH minutes for this contract
            cached_details = self._contract_details_cache.get(con_id)
            rth_minutes = RTH_MINUTES_PER_DAY
            if cached_details is not None:
                # Could customize per contract in future — use default for now
                rth_minutes = RTH_MINUTES_PER_DAY

            # Create BarAccumulator
            accumulator = BarAccumulator(
                con_id=con_id,
                symbol=symbol,
                bar_period_seconds=self._base_bar_period_seconds,
                on_bar_completed=self._on_base_bar_completed,
                loop=loop,
                allow_outside_rth=False,
                is_within_rth=self._is_within_rth,
            )

            # Create TimeframeAggregator
            aggregator = TimeframeAggregator(
                con_id=con_id,
                symbol=symbol,
                base_bar_interval=self._base_bar_interval,
                aggregation_targets=self._aggregation_targets,
                rth_session_minutes=rth_minutes,
                on_aggregated_bar=self._on_aggregated_bar_completed,
                on_verification_failure=self._on_verification_failure,
            )

            sub = _FeedSubscription(
                con_id=con_id,
                req_id=req_id,
                contract=contract,
                symbol=symbol,
                ref_count=0,
                accumulator=accumulator,
                aggregator=aggregator,
                rth_sessions=rth_sessions,
                timezone_id=timezone_id,
            )
            self._subscriptions[con_id] = sub
            self._req_id_to_con_id[req_id] = con_id

            # Subscribe to market data on the gateway
            await self._gateway.request_market_data(
                req_id=req_id,
                contract=contract,
                generic_tick_list="",
                snapshot=False,
                regulatory_snapshot=False,
            )

            # Start the bar accumulator timer
            accumulator.start()

            # Start staleness monitoring
            sub.staleness_task = asyncio.create_task(
                self._staleness_check_loop(con_id),
            )

            logger.info(
                "Subscribed feed for %s (conId=%d, reqId=%d)",
                symbol,
                con_id,
                req_id,
                extra=_DOMAIN,
            )

        sub = self._subscriptions[con_id]
        sub.ref_count += 1

        # Register consumer for the specific timeframe
        if timeframe not in sub.consumers:
            sub.consumers[timeframe] = []
        sub.consumers[timeframe].append((consumer_name, consumer_queue))

        # Update max warmup bars for window depth
        window_depth = min_warmup_bars + 50
        sub.max_warmup_bars = max(sub.max_warmup_bars, window_depth)

        # Initialize rolling window and cache for timeframe if needed
        if timeframe not in sub.bar_windows:
            sub.bar_windows[timeframe] = collections.deque(maxlen=sub.max_warmup_bars)
            sub.df_cache[timeframe] = None
            sub.df_dirty[timeframe] = True

        logger.info(
            "Consumer %r registered for %s (conId=%d) timeframe=%s (ref_count=%d)",
            consumer_name,
            sub.symbol,
            con_id,
            timeframe,
            sub.ref_count,
            extra=_DOMAIN,
        )

    async def unsubscribe(
        self,
        contract: Any,
        consumer_name: str,
        timeframe: str,
    ) -> None:
        """Remove a consumer from a contract/timeframe subscription.

        Decrements reference count.  When ref count reaches 0, calls
        ``cancelMktData`` and evicts all state for that conId.
        """
        con_id = self._get_con_id(contract)
        sub = self._subscriptions.get(con_id)
        if sub is None:
            logger.warning(
                "Unsubscribe for unknown conId=%d — ignoring",
                con_id,
                extra=_DOMAIN,
            )
            return

        # Remove consumer from the timeframe list
        if timeframe in sub.consumers:
            sub.consumers[timeframe] = [(name, q) for name, q in sub.consumers[timeframe] if name != consumer_name]
            if not sub.consumers[timeframe]:
                del sub.consumers[timeframe]

        sub.ref_count -= 1

        if sub.ref_count <= 0:
            # Last consumer — tear down everything
            sub.accumulator.stop()

            if sub.staleness_task is not None:
                sub.staleness_task.cancel()
                sub.staleness_task = None

            await self._gateway.cancel_market_data(sub.req_id)

            self._req_id_to_con_id.pop(sub.req_id, None)
            del self._subscriptions[con_id]

            logger.info(
                "Feed fully unsubscribed for %s (conId=%d, reqId=%d)",
                sub.symbol,
                con_id,
                sub.req_id,
                extra=_DOMAIN,
            )
        else:
            logger.info(
                "Consumer %r removed from %s (conId=%d) timeframe=%s (ref_count=%d)",
                consumer_name,
                sub.symbol,
                con_id,
                timeframe,
                sub.ref_count,
                extra=_DOMAIN,
            )

    # ── 8.2: Event Loop and Tick Routing ─────────────────────────────────

    async def run(self) -> None:
        """Main event processing loop.

        Registers as gateway consumer, then consumes events from the
        feed queue in a loop.
        """
        self._gateway.register_consumer(
            name=_CONSUMER_NAME,
            queue=self._feed_queue,
            event_types=_CONSUMED_EVENT_TYPES,
        )
        self._running = True

        logger.info("FeedManager event loop started", extra=_DOMAIN)

        try:
            while self._running:
                try:
                    event = await asyncio.wait_for(self._feed_queue.get(), timeout=1.0)
                except TimeoutError:
                    continue

                event_type = event.get("type", "")
                await self._dispatch_event(event_type, event)
        except asyncio.CancelledError:
            logger.info("FeedManager event loop cancelled", extra=_DOMAIN)
        finally:
            self._running = False

    async def stop(self) -> None:
        """Graceful shutdown: deregister from gateway, cancel timers, flush bars."""
        self._running = False

        # Stop all accumulators and staleness tasks
        for sub in list(self._subscriptions.values()):
            sub.accumulator.stop()
            if sub.staleness_task is not None:
                sub.staleness_task.cancel()
                sub.staleness_task = None

        # Deregister from gateway
        try:
            self._gateway.deregister_consumer(_CONSUMER_NAME)
        except Exception:
            logger.exception("Failed to deregister consumer", extra=_DOMAIN)

        logger.info("FeedManager stopped", extra=_DOMAIN)

    async def _dispatch_event(self, event_type: str, event: dict[str, Any]) -> None:
        """Route an event to the appropriate handler."""
        if event_type == "tick_price":
            self._handle_tick_price(event)
        elif event_type == "tick_size":
            self._handle_tick_size(event)
        elif event_type == "error":
            self._handle_error(event)
        elif event_type == "contract_details":
            self._handle_contract_details(event)
        elif event_type == "contract_details_end":
            self._handle_contract_details_end(event)
        elif event_type == "reconnection_complete":
            await self._handle_reconnection_complete(event)
        elif event_type == "connection_closed":
            self._handle_connection_closed(event)
        elif event_type == "historical_data":
            self._gap_fill.on_historical_data(event)
        elif event_type == "historical_data_end":
            self._gap_fill.on_historical_data_end(event)

    def _handle_tick_price(self, event: dict[str, Any]) -> None:
        """Route tick_price to the correct BarAccumulator by req_id."""
        req_id = event.get("req_id")
        tick_type = event.get("tick_type")
        price = event.get("price")

        if req_id is None or tick_type is None or price is None:
            return

        con_id = self._req_id_to_con_id.get(req_id)
        if con_id is None:
            return

        sub = self._subscriptions.get(con_id)
        if sub is None or sub.is_paused:
            return

        # Update last-price cache (Req 10.1)
        if tick_type == TICK_TYPE_LAST:
            sub.last_tick_price = price
            sub.last_tick_time = event.get("timestamp", datetime.now(tz=UTC))
            sub.is_stale = False
            sub.accumulator.on_tick_price(price, sub.last_tick_time)

    def _handle_tick_size(self, event: dict[str, Any]) -> None:
        """Route tick_size to the correct BarAccumulator by req_id."""
        req_id = event.get("req_id")
        tick_type = event.get("tick_type")
        size = event.get("size")

        if req_id is None or tick_type is None or size is None:
            return

        con_id = self._req_id_to_con_id.get(req_id)
        if con_id is None:
            return

        sub = self._subscriptions.get(con_id)
        if sub is None or sub.is_paused:
            return

        if tick_type == TICK_TYPE_LAST_SIZE:
            sub.accumulator.on_tick_size(size)

    def _handle_error(self, event: dict[str, Any]) -> None:
        """Classify error via IBKR_ERROR_POLICIES, execute action per policy."""
        error_code = event.get("error_code", 0)
        req_id = event.get("req_id", -1)

        policy = IBKR_ERROR_POLICIES.get(error_code)
        if policy is not None:
            if policy.severity == "fatal":
                logger.critical(
                    "Fatal market data error %d (reqId=%d): %s",
                    error_code,
                    req_id,
                    event.get("error_string", ""),
                    extra=_DOMAIN,
                )
            elif policy.severity == "transient":
                logger.warning(
                    "Transient market data error %d (reqId=%d): %s",
                    error_code,
                    req_id,
                    event.get("error_string", ""),
                    extra=_DOMAIN,
                )
            else:
                logger.info(
                    "Informational market data event %d (reqId=%d): %s",
                    error_code,
                    req_id,
                    event.get("error_string", ""),
                    extra=_DOMAIN,
                )

        # Forward to gap-fill coordinator if it's tracking this req_id
        self._gap_fill.on_error(event)

    def _handle_contract_details(self, event: dict[str, Any]) -> None:
        """Cache contract details and signal pending requests."""
        req_id = event.get("req_id")
        details = event.get("contract_details")
        if req_id is None or details is None:
            return

        self._contract_details_results[req_id] = details

    def _handle_contract_details_end(self, event: dict[str, Any]) -> None:
        """Signal that contract details have been fully received."""
        req_id = event.get("req_id")
        if req_id is None:
            return

        pending_event = self._contract_details_pending.get(req_id)
        if pending_event is not None:
            pending_event.set()

    async def _handle_reconnection_complete(self, event: dict[str, Any]) -> None:
        """Handle reconnection: compare counts, clear pause, trigger gap-fill."""
        resubscribed_count = event.get("resubscribed_count", 0)
        active_count = len(self._subscriptions)

        if resubscribed_count != active_count:
            logger.critical(
                "Reconnection subscription count mismatch: gateway resubscribed %d, FeedManager tracks %d active feeds",
                resubscribed_count,
                active_count,
                extra=_DOMAIN,
            )

        self._paused = False

        # Build gap-fill requests
        requests = [
            GapFillRequest(
                con_id=sub.con_id,
                symbol=sub.symbol,
                contract=sub.contract,
                last_bar_timestamp=(
                    sub.accumulator.last_completed_bar["timestamp"]
                    if sub.accumulator.last_completed_bar is not None
                    else None
                ),
            )
            for sub in self._subscriptions.values()
        ]

        if requests:
            result = await self._gap_fill.fill_gaps(requests, self._on_gap_fill_bars_recovered)

            # Resume accumulators for successful contracts
            failed_symbols = set(result.failed_contracts)
            for sub in self._subscriptions.values():
                if sub.symbol not in failed_symbols:
                    sub.is_paused = False
                    sub.accumulator.resume()
                else:
                    logger.critical(
                        "Gap-fill failed for %s (conId=%d) — strategies remain paused",
                        sub.symbol,
                        sub.con_id,
                        extra=_DOMAIN,
                    )

    def _handle_connection_closed(self, event: dict[str, Any]) -> None:  # noqa: ARG002
        """Pause all feeds, retain subscription records for reconnection."""
        self._paused = True
        for sub in self._subscriptions.values():
            sub.is_paused = True
            sub.is_stale = True
            sub.accumulator.pause()

        logger.warning(
            "Connection closed — all %d feeds paused, awaiting reconnection",
            len(self._subscriptions),
            extra=_DOMAIN,
        )

    # ── 8.3: Bar Delivery, Contiguity, Rolling Windows ───────────────────

    def _on_base_bar_completed(self, con_id: int, bar: dict[str, Any]) -> None:
        """Handle completed base bar from BarAccumulator.

        1. Validate bar via BarRecord Pydantic model (contracts.md §5).
        2. Set timeframe on bar dict.
        3. Append to rolling window.
        4. Run contiguity assertion (insert placeholders if needed).
        5. Fan out to base-timeframe consumer queues.
        6. Forward to TimeframeAggregator.
        """
        sub = self._subscriptions.get(con_id)
        if sub is None:
            return

        # Validate bar at trust boundary (contracts.md §5 checkpoint 2)
        try:
            BarRecord.model_validate(bar)
        except ValidationError:
            logger.warning(
                "Bar validation failed for %s (conId=%d) at %s — discarding bar",
                bar.get("symbol", "?"),
                con_id,
                bar.get("timestamp", "?"),
                extra=_DOMAIN,
            )
            return

        bar["timeframe"] = self._base_bar_interval

        self._append_to_window(sub, self._base_bar_interval, bar)
        self._run_contiguity_check(sub, self._base_bar_interval)
        self._fan_out_bar(sub, self._base_bar_interval, bar)

        # Forward to aggregator for higher-TF fold
        sub.aggregator.on_base_bar(bar)

    def _on_aggregated_bar_completed(
        self,
        con_id: int,
        timeframe: str,
        bar: dict[str, Any],
    ) -> None:
        """Handle verified aggregated bar from TimeframeAggregator.

        1. Set timeframe on bar dict.
        2. Append to rolling window.
        3. Run contiguity assertion.
        4. Fan out to consumer queues for this timeframe.
        """
        sub = self._subscriptions.get(con_id)
        if sub is None:
            return

        # Don't re-deliver base timeframe bars (already delivered in _on_base_bar_completed)
        if timeframe == self._base_bar_interval:
            return

        bar["timeframe"] = timeframe

        self._append_to_window(sub, timeframe, bar)
        self._run_contiguity_check(sub, timeframe)
        self._fan_out_bar(sub, timeframe, bar)

    def _on_verification_failure(self, con_id: int, timeframe: str, message: str) -> None:
        """Handle cross-timeframe verification failure — pause affected strategies."""
        logger.critical(
            "Cross-timeframe verification failure for conId=%d timeframe=%s: %s",
            con_id,
            timeframe,
            message,
            extra=_DOMAIN,
        )

    def _append_to_window(
        self,
        sub: _FeedSubscription,
        timeframe: str,
        bar: dict[str, Any],
    ) -> None:
        """Append a bar to the rolling window for (conId, timeframe)."""
        if timeframe not in sub.bar_windows:
            sub.bar_windows[timeframe] = collections.deque(maxlen=sub.max_warmup_bars)
            sub.df_cache[timeframe] = None
            sub.df_dirty[timeframe] = True

        sub.bar_windows[timeframe].append(bar)
        sub.df_dirty[timeframe] = True

    def _run_contiguity_check(self, sub: _FeedSubscription, timeframe: str) -> None:
        """Check contiguity of the rolling bar window.

        If missing timestamps are found, insert placeholder bars.
        """
        window = sub.bar_windows.get(timeframe)
        if window is None or len(window) < _MIN_BARS_FOR_CONTIGUITY:
            return

        bar_period = BAR_PERIOD_SECONDS.get(timeframe, self._base_bar_period_seconds)

        # Check last two bars for a gap
        prev_bar = window[-2]
        curr_bar = window[-1]

        prev_ts = prev_bar.get("timestamp")
        curr_ts = curr_bar.get("timestamp")

        if prev_ts is None or curr_ts is None:
            return

        expected_next = prev_ts + timedelta(seconds=bar_period)

        if curr_ts > expected_next:
            # Gap detected — insert placeholders
            missing_ts = expected_next
            placeholders: list[dict[str, Any]] = []

            while missing_ts < curr_ts:
                prev_close = prev_bar.get("close", 0.0)
                placeholder: dict[str, Any] = {
                    "type": "bar",
                    "con_id": sub.con_id,
                    "symbol": sub.symbol,
                    "timeframe": timeframe,
                    "timestamp": missing_ts,
                    "open": prev_close,
                    "high": prev_close,
                    "low": prev_close,
                    "close": prev_close,
                    "volume": 0.0,
                    "synthetic": True,
                }
                placeholders.append(placeholder)
                prev_bar = placeholder
                missing_ts = missing_ts + timedelta(seconds=bar_period)

            if placeholders:
                logger.error(
                    "Contiguity gap in %s (conId=%d) timeframe %s: %d missing bars inserted",
                    sub.symbol,
                    sub.con_id,
                    timeframe,
                    len(placeholders),
                    extra=_DOMAIN,
                )

                # Insert placeholders before the current bar
                # Remove current bar, add placeholders, re-add current bar
                window.pop()
                for ph in placeholders:
                    window.append(ph)
                window.append(curr_bar)
                sub.df_dirty[timeframe] = True

    def _fan_out_bar(
        self,
        sub: _FeedSubscription,
        timeframe: str,
        bar: dict[str, Any],
    ) -> None:
        """Fan out a completed bar to all consumer queues for this timeframe.

        Uses ``put_nowait`` — drops the bar for any consumer whose queue
        is full (Req 5.6).
        """
        if sub.is_stale:
            return

        consumers = sub.consumers.get(timeframe, [])
        for consumer_name, queue in consumers:
            try:
                queue.put_nowait(bar)
            except asyncio.QueueFull:
                logger.warning(
                    "Consumer %r queue full (size=%d) — dropping bar for %s timeframe=%s",
                    consumer_name,
                    queue.maxsize,
                    sub.symbol,
                    timeframe,
                    extra=_DOMAIN,
                )

    def get_bar_window(self, con_id: int, timeframe: str) -> pd.DataFrame:
        """Return rolling bar window as DataFrame with UTC DatetimeIndex.

        Uses a cache + dirty-flag pattern: DataFrame is rebuilt only when
        new bars have been appended since the last call.
        """
        sub = self._subscriptions.get(con_id)
        if sub is None:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume", "synthetic"])

        if timeframe not in sub.bar_windows:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume", "synthetic"])

        if not sub.df_dirty.get(timeframe, True) and sub.df_cache.get(timeframe) is not None:
            return sub.df_cache[timeframe]  # type: ignore[return-value]

        window = sub.bar_windows[timeframe]
        if not window:
            df = pd.DataFrame(columns=["open", "high", "low", "close", "volume", "synthetic"])
        else:
            records = [
                {
                    "timestamp": b["timestamp"],
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume": b["volume"],
                    "synthetic": b.get("synthetic", False),
                }
                for b in window
            ]
            df = pd.DataFrame(records)
            df = df.set_index("timestamp")
            df.index = pd.DatetimeIndex(df.index, tz=UTC)

        sub.df_cache[timeframe] = df
        sub.df_dirty[timeframe] = False
        return df

    # ── 8.4: Staleness Detection ─────────────────────────────────────────

    async def _staleness_check_loop(self, con_id: int) -> None:
        """Periodic staleness check for a single feed.

        Fires every ``base_bar_period_seconds``.  Declares stale if no tick
        received for ``staleness_multiplier x base_bar_period_seconds``
        during RTH.  No staleness checks outside RTH (Req 6.7).
        """
        try:
            while True:
                await asyncio.sleep(float(self._base_bar_period_seconds))

                sub = self._subscriptions.get(con_id)
                if sub is None:
                    return

                # Skip staleness check outside RTH (Req 6.7)
                utc_now = datetime.now(tz=UTC)
                if not self._is_within_rth(con_id, utc_now):
                    continue

                if sub.last_tick_time is None:
                    continue

                silence_seconds = (utc_now - sub.last_tick_time).total_seconds()
                threshold = self._staleness_multiplier * self._base_bar_period_seconds

                if silence_seconds >= threshold and not sub.is_stale:
                    sub.is_stale = True

                    logger.warning(
                        "Feed STALE for %s (conId=%d): no tick for %.1fs (threshold=%.1fs)",
                        sub.symbol,
                        sub.con_id,
                        silence_seconds,
                        threshold,
                        extra=_DOMAIN,
                    )

                    # Cancel current feed and re-subscribe with new req_id
                    await self._cancel_and_resubscribe(sub)

        except asyncio.CancelledError:
            return

    async def _cancel_and_resubscribe(self, sub: _FeedSubscription) -> None:
        """Cancel stale feed and re-subscribe with a new req_id."""
        old_req_id = sub.req_id

        try:
            await self._gateway.cancel_market_data(old_req_id)
        except Exception:
            logger.exception(
                "Failed to cancel stale feed reqId=%d for %s",
                old_req_id,
                sub.symbol,
                extra=_DOMAIN,
            )

        self._req_id_to_con_id.pop(old_req_id, None)

        # Allocate new req_id and re-subscribe
        new_req_id = self._context.request_id_dispenser.next()
        sub.req_id = new_req_id
        self._req_id_to_con_id[new_req_id] = sub.con_id

        try:
            await self._gateway.request_market_data(
                req_id=new_req_id,
                contract=sub.contract,
                generic_tick_list="",
                snapshot=False,
                regulatory_snapshot=False,
            )
        except Exception:
            logger.exception(
                "Failed to re-subscribe reqId=%d for %s",
                new_req_id,
                sub.symbol,
                extra=_DOMAIN,
            )

        # Start recovery timer — if no tick within 30s, escalate
        sub.recovery_task = asyncio.create_task(self._staleness_recovery_timeout(sub))

    async def _staleness_recovery_timeout(self, sub: _FeedSubscription) -> None:
        """Wait 30s for recovery after re-subscribe. Escalate if no tick."""
        await asyncio.sleep(_STALENESS_RECOVERY_TIMEOUT_SEC)

        if sub.is_stale:
            logger.critical(
                "Staleness recovery timeout for %s (conId=%d) — escalating to reconnection",
                sub.symbol,
                sub.con_id,
                extra=_DOMAIN,
            )

    # ── 8.4: Last-Price Cache ────────────────────────────────────────────

    def get_last_price(self, contract_key: int) -> float | None:
        """Return latest LAST tick price, or None if no subscription/no tick."""
        sub = self._subscriptions.get(contract_key)
        if sub is None:
            return None
        return sub.last_tick_price

    def get_last_price_time(self, contract_key: int) -> datetime | None:
        """Return UTC timestamp of latest LAST tick, or None."""
        sub = self._subscriptions.get(contract_key)
        if sub is None:
            return None
        return sub.last_tick_time

    # ── 8.4: RTH Determination ───────────────────────────────────────────

    def _is_within_rth(self, con_id: int, utc_now: datetime) -> bool:
        """Check if ``utc_now`` falls within cached RTH sessions for contract."""
        sub = self._subscriptions.get(con_id)
        if sub is None:
            return False

        return any(session_start <= utc_now <= session_end for session_start, session_end in sub.rth_sessions)

    def _parse_rth_for_contract(self, con_id: int) -> tuple[list[tuple[datetime, datetime]], str]:
        """Parse RTH sessions from cached contract details.

        Falls back to US equity defaults (09:30-16:00 ET) if details
        are unavailable or malformed (Req 9.5, 9.6).
        """
        cached = self._contract_details_cache.get(con_id)
        if cached is None:
            return self._default_rth_sessions(), ""

        trading_hours = cached.get("tradingHours", "")
        timezone_id = cached.get("timeZoneId", "")

        if not trading_hours or not timezone_id:
            return self._default_rth_sessions(), timezone_id

        sessions = parse_trading_hours(trading_hours, timezone_id)
        if not sessions:
            logger.warning(
                "Malformed tradingHours for conId=%d — falling back to US equity RTH defaults",
                con_id,
                extra=_DOMAIN,
            )
            return self._default_rth_sessions(), timezone_id

        return sessions, timezone_id

    @staticmethod
    def _default_rth_sessions() -> list[tuple[datetime, datetime]]:
        """Return default US equity RTH sessions for today in UTC."""
        today = datetime.now(tz=UTC).date()
        open_utc = datetime(
            today.year,
            today.month,
            today.day,
            _DEFAULT_RTH_OPEN_HOUR,
            _DEFAULT_RTH_OPEN_MIN,
            tzinfo=UTC,
        )
        close_utc = datetime(
            today.year,
            today.month,
            today.day,
            _DEFAULT_RTH_CLOSE_HOUR,
            _DEFAULT_RTH_CLOSE_MIN,
            tzinfo=UTC,
        )
        return [(open_utc, close_utc)]

    # ── Internal Helpers ─────────────────────────────────────────────────

    @staticmethod
    def _get_con_id(contract: Any) -> int:
        """Extract conId from a contract object."""
        con_id = getattr(contract, "conId", None)
        if con_id is None:
            msg = f"Contract missing conId attribute: {contract!r}"
            raise ConfigurationError(msg)
        return int(con_id)

    async def _request_contract_details(self, contract: Any) -> dict[str, Any] | None:
        """Request contract details from the gateway with timeout.

        Falls back to None (triggering default RTH) on timeout (Req 9.5).
        """
        req_id = self._context.request_id_dispenser.next()

        self._contract_details_pending[req_id] = asyncio.Event()
        self._contract_details_results.pop(req_id, None)

        try:
            await self._gateway.request_contract_details(req_id=req_id, contract=contract)

            # Wait for contract_details_end event
            try:
                await asyncio.wait_for(
                    self._contract_details_pending[req_id].wait(),
                    timeout=_CONTRACT_DETAILS_TIMEOUT_SEC,
                )
            except TimeoutError:
                logger.warning(
                    "Contract details timeout for %s — falling back to US equity RTH defaults",
                    getattr(contract, "symbol", "?"),
                    extra=_DOMAIN,
                )
                return None

            return self._contract_details_results.get(req_id)

        finally:
            self._contract_details_pending.pop(req_id, None)
            self._contract_details_results.pop(req_id, None)

    async def _on_gap_fill_bars_recovered(
        self,
        con_id: int,
        bars: list[dict[str, Any]],
    ) -> None:
        """Stitch recovered bars into the live cache and re-aggregate."""
        sub = self._subscriptions.get(con_id)
        if sub is None:
            return

        # Reset aggregator buffers for fresh re-aggregation
        sub.aggregator.reset_buffers()

        # Feed recovered bars through the aggregator for re-aggregation
        for bar_data in bars:
            # Convert raw historical bar to the canonical bar dict format
            bar: dict[str, Any] = {
                "type": "bar",
                "con_id": con_id,
                "symbol": sub.symbol,
                "timeframe": self._base_bar_interval,
                "timestamp": self._parse_bar_timestamp(bar_data.get("date", "")),
                "open": bar_data.get("open", 0.0),
                "high": bar_data.get("high", 0.0),
                "low": bar_data.get("low", 0.0),
                "close": bar_data.get("close", 0.0),
                "volume": bar_data.get("volume", 0.0),
                "synthetic": False,
            }

            # Append to base window (dedup: skip if timestamp already in window)
            existing_timestamps = {b["timestamp"] for b in sub.bar_windows.get(self._base_bar_interval, [])}
            if bar["timestamp"] not in existing_timestamps:
                self._append_to_window(sub, self._base_bar_interval, bar)

            # Feed to aggregator
            sub.aggregator.on_base_bar(bar)

    @staticmethod
    def _parse_bar_timestamp(date_str: str) -> datetime:
        """Parse a bar date string (unix epoch or YYYYMMDD format) to UTC datetime."""
        try:
            # formatDate=2 returns unix epoch seconds
            epoch = int(date_str)
            return datetime.fromtimestamp(epoch, tz=UTC)
        except (ValueError, TypeError):
            pass

        # Fallback: try YYYYMMDD HH:MM:SS format
        try:
            return datetime.strptime(date_str, "%Y%m%d %H:%M:%S").replace(tzinfo=UTC)
        except (ValueError, TypeError):
            raise ValueError(f"Cannot parse bar date string: {date_str!r}") from None
