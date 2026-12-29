# Design Document — Feature 4.3: Live Market Data Feed & Bar Aggregator

## Overview

Feature 4.3 converts streaming IBKR tick data into completed OHLCV bars at configurable timeframes, enforces bar completeness via wall-clock timers, generates zero-volume placeholder bars during quiet periods, aggregates base bars into higher timeframes with cross-timeframe integrity verification, detects data staleness, manages feed subscriptions with reference-counted deduplication, provides last-price caching for downstream consumers, and coordinates historical gap-fill after reconnections.

Four classes split across four modules in `src/data/live/`:

| Module | Class | Responsibility |
|--------|-------|---------------|
| `feed_manager.py` | `FeedManager` | Subscription lifecycle, tick routing, staleness detection, bar delivery, last-price cache, consumer queue fan-out |
| `bar_accumulator.py` | `BarAccumulator` | Tick-to-bar construction, wall-clock timers, placeholder generation |
| `aggregator.py` | `TimeframeAggregator` | OHLCV fold, cross-timeframe verification, daily bar visibility |
| `gap_fill.py` | `GapFillCoordinator` | Reconnection gap-fill, chunking, pacing, stitch + re-aggregation |

A prerequisite Task 0 adds two outbound methods (`request_historical_data`, `request_contract_details`) to the existing `IBKRGateway`.

---

## Architecture

### Data Flow

```
IBKRGateway (janus → dispatcher → consumer queue)
    │
    ▼
FeedManager._event_loop()
    ├── tick_price / tick_size → route by req_id → BarAccumulator.on_tick_price() / .on_tick_size()
    ├── error → classify via IBKR_ERROR_POLICIES → handle per policy
    ├── contract_details → cache RTH schedule → resume subscription activation
    ├── contract_details_end → mark contract details received
    ├── reconnection_complete → trigger GapFillCoordinator
    ├── connection_closed → pause, mark all feeds stale
    ├── historical_data → forward to GapFillCoordinator
    └── historical_data_end → forward to GapFillCoordinator
    
BarAccumulator (one per contract)
    │ wall-clock timer fires
    ▼
Completed base bar dict
    │
    ├── FeedManager._on_base_bar_completed()
    │   ├── Contiguity assertion on rolling window
    │   ├── Append to rolling window (deque)
    │   ├── Fan out to base-timeframe consumer queues
    │   └── Forward to TimeframeAggregator
    │
    ▼
TimeframeAggregator (one per contract)
    │ N constituent bars accumulated
    ▼
Verified aggregated bar dict
    │
    └── FeedManager delivers to higher-timeframe consumer queues
```

### Module Dependency DAG

```
src/data/live/feed_manager.py
    ├── imports: src/core/config.py (SystemConfig)
    ├── imports: src/core/const.py (BAR_PERIOD_SECONDS, VALID_BAR_SIZES, BAR_SIZE_MINUTES, RTH_MINUTES_PER_DAY, MAX_DURATION_MAP, DURATION_STR_MAP)
    ├── imports: src/core/errors.py (IBKR_ERROR_POLICIES, ErrorPolicy)
    ├── imports: src/core/context.py (LiveContext) — TYPE_CHECKING only
    ├── imports: src/data/historical/normalizer.py (parse_trading_hours)
    ├── imports: src/data/live/bar_accumulator.py (BarAccumulator)
    ├── imports: src/data/live/aggregator.py (TimeframeAggregator)
    └── imports: src/data/live/gap_fill.py (GapFillCoordinator)

src/data/live/bar_accumulator.py
    └── imports: src/core/const.py (BAR_PERIOD_SECONDS)

src/data/live/aggregator.py
    ├── imports: src/core/const.py (BAR_PERIOD_SECONDS, BAR_SIZE_MINUTES, RTH_MINUTES_PER_DAY, VALID_BAR_SIZES)
    └── imports: math (isclose)

src/data/live/gap_fill.py
    ├── imports: src/core/const.py (MAX_DURATION_MAP, DURATION_STR_MAP, BAR_PERIOD_SECONDS)
    └── imports: src/core/errors.py (IBKR_ERROR_POLICIES)
```

**No module in `src/data/live/` imports from `src/gateway/`**. The gateway instance is passed via constructor injection as `Any` (duck-typed).

---

## Components and Interfaces

### Task 0 — Gateway Prerequisite Methods

Two methods added to `IBKRGateway` in `src/gateway/gateway.py`, following the exact pattern of existing `request_market_data()`:

```python
# In IBKRGateway class body

async def request_historical_data(
    self,
    req_id: int,
    contract: Any,
    end_date_time: str,
    duration_str: str,
    bar_size_setting: str,
    what_to_show: str,
    use_rth: int,
    format_date: int,
    keep_up_to_date: bool,
) -> None:
    """Request historical data via EClient.reqHistoricalData().

    Performs connection-state and kill-switch precondition checks,
    acquires rate limiter, then delegates to EClient.
    """
    self._check_outbound_preconditions("request_historical_data")
    await self._acquire_rate_limit()
    EClient.reqHistoricalData(
        self,
        reqId=req_id,
        contract=contract,
        endDateTime=end_date_time,
        durationStr=duration_str,
        barSizeSetting=bar_size_setting,
        whatToShow=what_to_show,
        useRTH=use_rth,
        formatDate=format_date,
        keepUpToDate=keep_up_to_date,
        chartOptions=[],
    )

async def request_contract_details(
    self,
    req_id: int,
    contract: Any,
) -> None:
    """Request contract details via EClient.reqContractDetails().

    Performs connection-state and kill-switch precondition checks,
    acquires rate limiter, then delegates to EClient.
    """
    self._check_outbound_preconditions("request_contract_details")
    await self._acquire_rate_limit()
    EClient.reqContractDetails(self, req_id, contract)
```

These are instance methods on the gateway. They are NOT added to `src/gateway/__init__.py`'s `__all__` — downstream code accesses them via the injected gateway object, not package-level imports.

---

### FeedManager (`src/data/live/feed_manager.py`)

The central coordinator. Owns BarAccumulator and TimeframeAggregator instances per contract. Manages subscription lifecycle, tick routing, staleness detection, bar delivery, and last-price caching.

```python
class FeedManager:
    """Live market data feed manager with reference-counted deduplication.

    Constructor-injected dependencies (no imports from src/gateway/):
      - gateway: duck-typed (Any) — must have register_consumer, deregister_consumer,
        request_market_data, cancel_market_data, request_historical_data,
        request_contract_details methods
      - context: LiveContext — provides config and request_id_dispenser
    """

    # ── Constructor ──────────────────────────────────────────────────────

    def __init__(
        self,
        gateway: Any,
        context: LiveContext,
        *,
        consumer_queue_maxsize: int = 1_000,
        feed_queue_maxsize: int = 10_000,
        staleness_multiplier: float = 2.0,
        daily_bar_wait_timeout_sec: float = 120.0,
    ) -> None: ...

    # ── Subscription Lifecycle (Req 1) ──────────────────────────────────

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
        ...

    async def unsubscribe(
        self,
        contract: Any,
        consumer_name: str,
        timeframe: str,
    ) -> None:
        """Remove a consumer from a contract/timeframe subscription.

        Decrements reference count. When ref count reaches 0,
        calls cancelMktData and evicts all state for that conId.
        """
        ...

    # ── Event Loop ──────────────────────────────────────────────────────

    async def run(self) -> None:
        """Main event processing loop.

        Registers as gateway consumer for: tick_price, tick_size, error,
        contract_details, contract_details_end, reconnection_complete,
        historical_data, historical_data_end, connection_closed.

        Runs as a long-lived asyncio task. Consumes from self._feed_queue.
        """
        ...

    async def stop(self) -> None:
        """Graceful shutdown: deregister from gateway, cancel timers, flush bars."""
        ...

    # ── Bar Delivery (Req 5) ────────────────────────────────────────────

    def _on_base_bar_completed(
        self,
        con_id: int,
        bar: dict[str, Any],
    ) -> None:
        """Handle completed base bar from BarAccumulator.

        1. Append to rolling window for (conId, base_timeframe).
        2. Run contiguity assertion.
        3. Fan out to base-timeframe consumer queues.
        4. Forward to TimeframeAggregator for higher-TF fold.
        """
        ...

    def _on_aggregated_bar_completed(
        self,
        con_id: int,
        timeframe: str,
        bar: dict[str, Any],
    ) -> None:
        """Handle verified aggregated bar from TimeframeAggregator.

        1. Append to rolling window for (conId, timeframe).
        2. Run contiguity assertion.
        3. Fan out to consumer queues subscribed to this (conId, timeframe).
        """
        ...

    # ── Last-Price Cache (Req 10) ──────────────────────────────────────

    def get_last_price(self, contract_key: int) -> float | None:
        """Return latest LAST tick price, or None if no subscription/no tick."""
        ...

    def get_last_price_time(self, contract_key: int) -> datetime | None:
        """Return UTC timestamp of latest LAST tick, or None."""
        ...

    # ── Bar Window Access (Req 5.7) ────────────────────────────────────

    def get_bar_window(
        self,
        con_id: int,
        timeframe: str,
    ) -> pd.DataFrame:
        """Return rolling bar window as DataFrame with UTC DatetimeIndex.

        Columns: open, high, low, close, volume, synthetic (bool).
        Uses a cache + dirty-flag pattern: DataFrame is rebuilt only when
        new bars have been appended since the last call.
        """
        ...

    # ── Staleness Detection (Req 6) ────────────────────────────────────

    async def _staleness_check_loop(self, con_id: int) -> None:
        """Periodic staleness check for a single feed.

        Runs every base_bar_period_seconds. Checks if last tick time exceeds
        2× base interval during RTH. On staleness: mark stale, pause consumers,
        cancel + re-subscribe.
        """
        ...

    # ── RTH Determination (Req 9) ──────────────────────────────────────

    def _is_within_rth(self, con_id: int, utc_now: datetime) -> bool:
        """Check if utc_now falls within cached RTH sessions for contract."""
        ...
```

#### Internal State

```python
# Per-conId subscription state — intentionally mutable (not frozen).
# Fields like ref_count, is_stale, last_tick_price are mutated during
# the feed lifecycle. This is internal to FeedManager, never exposed.
@dataclass
class _FeedSubscription:
    """Internal mutable subscription record for a single conId."""
    con_id: int
    req_id: int
    contract: Any
    ref_count: int
    accumulator: BarAccumulator
    aggregator: TimeframeAggregator
    rth_sessions: list[tuple[datetime, datetime]]
    timezone_id: str
    last_tick_time: datetime | None
    last_tick_price: float | None
    is_stale: bool
    is_paused: bool
    staleness_task: asyncio.Task[None] | None
    # Maps (timeframe) -> list of (consumer_name, queue) pairs
    consumers: dict[str, list[tuple[str, asyncio.Queue[dict[str, Any]]]]]
    # Rolling bar windows per timeframe
    bar_windows: dict[str, collections.deque]
    # DataFrame cache per timeframe
    df_cache: dict[str, pd.DataFrame | None]
    df_dirty: dict[str, bool]
```

---

### BarAccumulator (`src/data/live/bar_accumulator.py`)

Builds OHLCV bars from streaming ticks for one contract at the base bar interval. Single-threaded (asyncio thread only, no locks).

```python
class BarAccumulator:
    """Tick-to-bar construction with wall-clock timers.

    Accessed only from the asyncio thread — no locking required.
    """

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
        """
        Parameters
        ----------
        con_id : int
            IBKR conId for this contract.
        symbol : str
            Human-readable symbol for logging.
        bar_period_seconds : int
            Bar period from BAR_PERIOD_SECONDS[config.data.base_bar_interval].
        on_bar_completed : Callable
            Callback invoked with (con_id, bar_dict) when a bar completes.
        loop : asyncio.AbstractEventLoop
            Event loop for scheduling wall-clock timers. Callers should
            obtain this via ``asyncio.get_running_loop()`` (not the deprecated
            ``asyncio.get_event_loop()``).
        allow_outside_rth : bool
            If False, suppress placeholder generation outside RTH.
        is_within_rth : Callable | None
            RTH check function from FeedManager. Required if allow_outside_rth is False.
        """
        ...

    # ── Tick ingestion ──────────────────────────────────────────────────

    def on_tick_price(self, price: float, utc_now: datetime) -> None:
        """Process a LAST (4) tick price.

        Guards: rejects non-finite prices (NaN, Inf) and prices <= 0.0
        with WARNING log + discard. Defense-in-depth per NFR-3.
        Updates in-progress bar: open (first tick), high, low, close.
        """
        ...

    def on_tick_size(self, size: float) -> None:
        """Process a LAST_SIZE (5) tick size.

        Guards: rejects non-finite sizes (NaN, Inf) and sizes < 0.0
        with WARNING log + discard. Defense-in-depth per NFR-3.
        Adds to accumulated volume.
        """
        ...

    # ── Timer management ────────────────────────────────────────────────

    def start(self) -> None:
        """Start the wall-clock timer chain.

        Computes offset to next bar boundary (clock-rounded), schedules
        the first call_later. Subsequent timers re-align via call_later chain.
        """
        ...

    def stop(self) -> None:
        """Cancel the timer and flush any partial bar (Req 2.13)."""
        ...

    def pause(self) -> None:
        """Halt bar accumulation (reconnection). Cancel timer, preserve state."""
        ...

    def resume(self) -> None:
        """Resume after gap-fill. Reset in-progress bar, restart timer."""
        ...

    # ── Internal ────────────────────────────────────────────────────────

    def _on_timer_fire(self) -> None:
        """Wall-clock timer callback.

        1. If ticks received: emit completed bar (synthetic=False).
        2. If no ticks and previous bar exists and within RTH: emit placeholder
           (OHLC=prev close, volume=0.0, synthetic=True).
        3. If no ticks and no previous bar (first bar): skip, log WARNING.
        4. Reset in-progress state.
        5. Schedule next timer via call_later(bar_period_seconds).
        """
        ...

    @property
    def last_completed_bar(self) -> dict[str, Any] | None:
        """Most recently emitted bar, for placeholder OHLC source."""
        ...

    @property
    def has_previous_bar(self) -> bool:
        """Whether at least one bar has been emitted (for placeholder eligibility)."""
        ...
```

#### Bar Dict Format (Plain dict, no Pydantic on hot path)

```python
bar_event: dict[str, Any] = {
    "type": "bar",
    "con_id": 265598,           # int: IBKR conId
    "symbol": "AAPL",           # str: human-readable symbol
    "timeframe": "5 mins",      # str: bar size string
    "timestamp": datetime(...),  # datetime: bar period OPEN time, UTC-aware
    "open": 150.25,             # float
    "high": 150.80,             # float
    "low": 150.10,              # float
    "close": 150.50,            # float
    "volume": 12345.0,          # float (0.0 for synthetic)
    "synthetic": False,         # bool
}
```

Invariants checked internally before emission (not Pydantic — assertion-level):
- `high >= max(open, close)` 
- `low <= min(open, close)`
- `volume >= 0.0`
- `timestamp` is UTC-aware

---

### TimeframeAggregator (`src/data/live/aggregator.py`)

Folds completed base bars into higher-timeframe bars using deterministic OHLCV aggregation. Performs cross-timeframe verification on every emission.

```python
class TimeframeAggregator:
    """Multi-timeframe OHLCV fold with cross-timeframe verification.

    One instance per contract, managing all target timeframes for that contract.
    """

    def __init__(
        self,
        con_id: int,
        symbol: str,
        base_bar_interval: str,
        aggregation_targets: list[str],
        rth_session_minutes: float,
        on_aggregated_bar: Callable[[int, str, dict[str, Any]], None],
        on_verification_failure: Callable[[int, str, str], None],
    ) -> None:
        """
        Parameters
        ----------
        con_id : int
            IBKR conId.
        symbol : str
            Human-readable symbol for logging.
        base_bar_interval : str
            From config.data.base_bar_interval (e.g. "5 mins").
        aggregation_targets : list[str]
            From config.data.aggregation_targets (e.g. ["15 mins", "1 hour", "1 day"]).
        rth_session_minutes : float
            RTH minutes per trading day for this contract (e.g., 390.0 for US equity).
        on_aggregated_bar : Callable
            Callback with (con_id, timeframe, bar_dict) on verified emission.
        on_verification_failure : Callable
            Callback with (con_id, timeframe, failure_message) when verification fails
            twice (after re-aggregation). FeedManager uses this to pause affected strategies.

        Raises
        ------
        ConfigurationError
            If any target is not in VALID_BAR_SIZES, or target period is not an
            exact multiple of base period, or RTH is not exact multiple for daily.
        """
        ...

    def on_base_bar(self, bar: dict[str, Any]) -> None:
        """Accept a completed base bar and fold into aggregation buffers.

        For each target timeframe:
          1. If target == base: pass through directly (no buffering).
          2. Append to constituent buffer.
          3. If buffer full (N constituents): fold, verify, emit.

        Discards bars with invalid OHLCV values (NaN, Inf, negative, high < low)
        with WARNING log. Discards out-of-order bars with WARNING log.
        """
        ...

    def _fold(self, constituents: list[dict[str, Any]]) -> dict[str, Any]:
        """Deterministic OHLCV fold.

        open  = constituents[0]["open"]
        high  = max(b["high"] for b in constituents)
        low   = min(b["low"] for b in constituents)
        close = constituents[-1]["close"]
        volume = sum(b["volume"] for b in constituents)
        timestamp = constituents[0]["timestamp"]
        synthetic = all(b["synthetic"] for b in constituents)
        """
        ...

    def _verify(
        self,
        aggregated: dict[str, Any],
        constituents: list[dict[str, Any]],
    ) -> bool:
        """Cross-timeframe verification using math.isclose(rel_tol=1e-10).

        Checks all 5 OHLCV fields. Returns True if all pass.
        """
        ...

    def reset_buffers(self) -> None:
        """Clear all aggregation buffers (used after gap-fill re-aggregation)."""
        ...

    @property
    def is_daily_bar_in_progress(self) -> bool:
        """Whether the daily aggregation buffer has any constituents (Req 11.1)."""
        ...
```

#### Constituent Count Computation

```python
# Computed at __init__ time, stored as dict[str, int]
# For intraday targets:
#   constituents_needed[target] = BAR_PERIOD_SECONDS[target] // BAR_PERIOD_SECONDS[base]
# For "1 day" target:
#   constituents_needed["1 day"] = round(rth_session_minutes / BAR_SIZE_MINUTES[base])
```

---

### GapFillCoordinator (`src/data/live/gap_fill.py`)

Orchestrates historical data retrieval after reconnection to fill gaps in the live bar cache.

```python
@dataclass(frozen=True)
class GapFillRequest:
    """Lightweight input for gap-fill — decouples GapFillCoordinator from FeedManager internals."""
    con_id: int
    symbol: str
    contract: Any
    last_bar_timestamp: datetime | None  # None if no bars in cache (full history needed)
```

```python
class GapFillCoordinator:
    """Reconnection gap-fill with pacing and chunking.

    Processes all subscribed contracts sequentially (alphabetical by symbol)
    with 11-second pacing between reqHistoricalData calls.
    """

    def __init__(
        self,
        gateway: Any,
        context: LiveContext,
        base_bar_interval: str,
    ) -> None: ...

    async def fill_gaps(
        self,
        requests: list[GapFillRequest],
        on_bars_recovered: Callable[[int, list[dict[str, Any]]], Awaitable[None]],
    ) -> GapFillResult:
        """Fill gaps for all subscribed contracts after reconnection.

        Parameters
        ----------
        requests : list[GapFillRequest]
            Gap-fill requests, one per contract. FeedManager constructs these
            from its internal subscription state. Alphabetical ordering by
            symbol is enforced internally by the coordinator.
        on_bars_recovered : Callable
            Async callback invoked with (con_id, recovered_bars) for each
            contract. FeedManager uses this to stitch bars into the cache
            and trigger re-aggregation.

        Returns
        -------
        GapFillResult
            Summary: total attempted, succeeded, failed, elapsed seconds.
        """
        ...

    async def _fill_single_contract(
        self,
        con_id: int,
        symbol: str,
        contract: Any,
        gap_start: datetime,
        gap_end: datetime,
        on_bars_recovered: Callable[[int, list[dict[str, Any]]], Awaitable[None]],
    ) -> bool:
        """Gap-fill for one contract. Chunks if gap exceeds max duration.

        Returns True on success, False on failure (after exhausting retries).
        """
        ...

    async def _request_chunk(
        self,
        req_id: int,
        contract: Any,
        end_dt: str,
        duration_str: str,
    ) -> list[dict[str, Any]]:
        """Issue one reqHistoricalData call and collect bars until historicalDataEnd.

        Waits on an asyncio.Event keyed by req_id. Returns collected bar list.
        Handles error events for this req_id per IBKR_ERROR_POLICIES.
        """
        ...

    def on_historical_data(self, event: dict[str, Any]) -> None:
        """Receive a historical_data event and buffer the bar."""
        ...

    def on_historical_data_end(self, event: dict[str, Any]) -> None:
        """Receive a historical_data_end event and signal completion."""
        ...

    def on_error(self, event: dict[str, Any]) -> None:
        """Receive an error event for a gap-fill request and handle per policy."""
        ...
```

#### GapFillResult

```python
@dataclass(frozen=True)
class GapFillResult:
    """Summary of gap-fill operation."""
    total_contracts: int
    succeeded: int
    failed: int
    failed_contracts: list[str]  # symbols that failed
    elapsed_seconds: float
```

---

### FeedCapacityError

```python
class FeedCapacityError(Exception):
    """Raised when subscription would exceed 100 concurrent market data lines (CT-04).

    Attributes:
        con_id: The conId that was rejected.
        symbol: Human-readable symbol.
        current_count: Number of currently active unique subscriptions.
    """
    def __init__(self, con_id: int, symbol: str, current_count: int) -> None:
        self.con_id = con_id
        self.symbol = symbol
        self.current_count = current_count
        super().__init__(
            f"Feed capacity exhausted: {current_count}/100 active feeds. "
            f"Cannot subscribe {symbol} (conId={con_id}). "
            f"Release an existing feed first (CT-04)."
        )
```

Defined in `src/data/live/feed_manager.py`. Added to `src/data/live/__init__.py` `__all__`.

---

### Package Exports (`src/data/live/__init__.py`)

```python
"""Live market data feed infrastructure.

Public API for cross-package consumption by Feature 5.1 (Strategy Dispatcher),
Feature 4.4 (Execution Manager price lookups), and live.py orchestration.
"""
from src.data.live.aggregator import TimeframeAggregator
from src.data.live.bar_accumulator import BarAccumulator
from src.data.live.feed_manager import FeedCapacityError, FeedManager
from src.data.live.gap_fill import GapFillCoordinator, GapFillRequest, GapFillResult

__all__: list[str] = [
    "BarAccumulator",
    "FeedCapacityError",
    "FeedManager",
    "GapFillCoordinator",
    "GapFillRequest",
    "GapFillResult",
    "TimeframeAggregator",
]
```

---

## Data Models

### Bar Event Dict (TD-2: Plain Dict)

All bar events use plain `dict[str, Any]` on the per-strategy `asyncio.Queue`, consistent with the gateway's established pattern. No Pydantic model on the hot path.

```python
# Base bar event
{
    "type": "bar",
    "con_id": int,          # IBKR conId
    "symbol": str,          # human-readable (e.g. "AAPL")
    "timeframe": str,       # bar size string (e.g. "5 mins", "15 mins")
    "timestamp": datetime,  # bar period OPEN time, UTC-aware
    "open": float,
    "high": float,
    "low": float,
    "close": float,
    "volume": float,        # 0.0 for synthetic bars
    "synthetic": bool,      # True for placeholder bars
}
```

### Upstream Event Dict Shapes (Verified from gateway.py code)

```python
# tick_price (gateway line ~500)
{"type": "tick_price", "timestamp": datetime, "req_id": int, "tick_type": int,
 "price": float, "attribs": dict[str, bool]}

# tick_size (gateway line ~520)
{"type": "tick_size", "timestamp": datetime, "req_id": int, "tick_type": int,
 "size": float}  # ibapi Decimal → float at gateway boundary

# contract_details (gateway line ~720)
{"type": "contract_details", "timestamp": datetime, "req_id": int,
 "contract_details": {"conId": int, "symbol": str, "secType": str,
     "exchange": str, "primaryExchange": str, "currency": str,
     "localSymbol": str, "contractMonth": str, "minTick": float,
     "multiplier": str, "tradingHours": str, "liquidHours": str,
     "timeZoneId": str}}

# contract_details_end (gateway line ~752)
{"type": "contract_details_end", "timestamp": datetime, "req_id": int}

# error (gateway line ~770)
{"type": "error", "timestamp": datetime, "req_id": int, "error_code": int,
 "error_string": str, "error_time": int, "severity": str,
 "error_policy": dict[str, Any], "advanced_order_reject_json": str}

# reconnection_complete (gateway line ~1430)
{"type": "reconnection_complete", "timestamp": datetime, "resubscribed_count": int}

# connection_closed (gateway line ~440)
{"type": "connection_closed", "timestamp": datetime}

# historical_data (gateway line ~545)
{"type": "historical_data", "timestamp": datetime, "req_id": int,
 "bar": {"date": str, "open": float, "high": float, "low": float,
         "close": float, "volume": float, "wap": float, "bar_count": int}}

# historical_data_end (gateway line ~570)
{"type": "historical_data_end", "timestamp": datetime, "req_id": int,
 "start": str, "end": str}
```

### IBKR Tick Type Constants

```python
TICK_TYPE_LAST: int = 4       # tickPrice with tick_type=4 → LAST trade price
TICK_TYPE_LAST_SIZE: int = 5  # tickSize with tick_type=5 → LAST trade size
```

Defined as module-level constants in `bar_accumulator.py`.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/gateway/gateway.py` → `IBKRGateway.run_dispatcher()` | tick_price, tick_size, error, contract_details, contract_details_end, reconnection_complete, connection_closed, historical_data, historical_data_end events | `asyncio.Queue` (registered consumer) | `dict[str, Any]` — shapes verified above | ✅ Code verified |
| `src/gateway/gateway.py` → `IBKRGateway.request_market_data()` | Outbound subscription call | Direct async method call from asyncio thread | `(req_id: int, contract: Any, generic_tick_list: str, snapshot: bool, regulatory_snapshot: bool)` | ✅ Code verified |
| `src/gateway/gateway.py` → `IBKRGateway.cancel_market_data()` | Outbound cancel call | Direct async method call | `(req_id: int)` | ✅ Code verified |
| `src/gateway/gateway.py` → `IBKRGateway.request_historical_data()` | Outbound gap-fill request | Direct async method call | See signature above | PLANNED — Task 0 adds this |
| `src/gateway/gateway.py` → `IBKRGateway.request_contract_details()` | Outbound contract details request | Direct async method call | See signature above | PLANNED — Task 0 adds this |
| `src/core/context.py` → `LiveContext` | Config + RequestIdDispenser | Constructor injection | Frozen dataclass: `config: SystemConfig`, `request_id_dispenser: RequestIdDispenser` | ✅ Code verified |
| `src/core/config.py` → `SystemConfig.data` | Base bar interval, aggregation targets | Attribute access on frozen model | `DataConfig.base_bar_interval: str`, `DataConfig.aggregation_targets: list[str]` | ✅ Code verified |
| `src/core/const.py` | Bar period lookup, valid bar sizes, max durations | Module-level constants | `BAR_PERIOD_SECONDS: dict[str, int]`, `VALID_BAR_SIZES: frozenset[str]`, etc. | ✅ Code verified |
| `src/core/errors.py` → `IBKR_ERROR_POLICIES` | Error classification for market data codes | Dict lookup | `dict[int, ErrorPolicy]` — 162, 321, 354, 366 classified | ✅ Code verified |
| `src/data/historical/normalizer.py` → `parse_trading_hours()` | RTH parsing | Direct function call | `(trading_hours_str: str, timezone_id: str) -> list[tuple[datetime, datetime]]` | ✅ Code verified |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| Feature 5.1 — Strategy Dispatcher | Completed bar events | Per-strategy `asyncio.Queue` (bounded, maxsize=1000) | Bar event `dict[str, Any]` — see format above | PLANNED — not yet implemented |
| Feature 5.1 — Strategy Dispatcher | Bar window DataFrame | `FeedManager.get_bar_window(con_id, timeframe) -> pd.DataFrame` | UTC DatetimeIndex, columns: open, high, low, close, volume, synthetic | PLANNED — not yet implemented |
| Feature 4.4 — Execution Manager (price cap guard) | Latest tick price | `FeedManager.get_last_price(con_id) -> float | None` | float or None | PLANNED — not yet implemented |
| Feature 5.4 — Kill Switch (mark-to-market) | Latest tick price | `FeedManager.get_last_price(con_id) -> float | None` | float or None | PLANNED — not yet implemented |
| Feature 5.3 — Live Drift Monitor | Bar history | `FeedManager.get_bar_window(con_id, timeframe) -> pd.DataFrame` | Same DataFrame format | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| None (all in-memory) | — | — | This feature has no SQLite persistence. All state (bar caches, rolling windows, subscription records, last-price cache) is in-memory per-process. Two live/paper processes share nothing. |

---

## Thread Boundary Compliance

| Boundary | Mechanism | Compliance |
|---|---|---|
| Inbound: tick/error events from ibapi | Gateway pushes to janus sync_q → dispatcher fans out to FeedManager's registered `asyncio.Queue` | ✅ Standard janus bridge per `tech_constraints.md` §2 |
| Outbound: reqMktData, cancelMktData, reqHistoricalData, reqContractDetails | Direct `await gateway.method()` calls from asyncio thread | ✅ Thread-safe via ibapi's internal Connection.lock |
| FeedManager internal state | Accessed only from asyncio thread (single-threaded) | ✅ No locks needed per `tech_constraints.md` §2 |
| BarAccumulator state | Accessed only from asyncio thread | ✅ No locks, Req 2.12 |
| Consumer queue delivery | `asyncio.Queue.put_nowait()` from asyncio thread | ✅ No cross-thread access |

---

## Configuration Schema

No new config.yaml keys. Uses existing:

```yaml
data:
  base_bar_interval: "5 mins"           # Existing — DataConfig.base_bar_interval
  aggregation_targets: ["5 mins", "15 mins", "1 hour", "4 hours", "1 day"]  # Existing — DataConfig.aggregation_targets
```

Runtime-configurable parameters passed via FeedManager constructor kwargs:
- `consumer_queue_maxsize: int = 1_000` — per-strategy queue bound
- `feed_queue_maxsize: int = 10_000` — FeedManager's own consumer queue from gateway
- `staleness_multiplier: float = 2.0` — multiplier for staleness threshold
- `daily_bar_wait_timeout_sec: float = 120.0` — timeout before skipping daily strategy wake

---

## Error Handling

| Error Code | Name | Source | Severity | Action | Req |
|---|---|---|---|---|---|
| 162 | Pacing violation | reqHistoricalData (gap-fill) | Transient | Wait 60s (per `IBKR_ERROR_POLICIES.backoff_seconds`), retry once. 2nd failure: skip chunk, record gap. | 7.9 |
| 321 | Server validation error | reqHistoricalData (gap-fill) | Transient | Wait 30s, retry up to 3 times. Final failure: skip contract, leave strategies paused. | 7.9 |
| 354 | Not subscribed | reqMktData | Fatal (per-contract) | Mark subscription as failed, log CRITICAL, do not retry. Alert operator. | 8.8 |
| 366 | No data found | reqHistoricalData (gap-fill) | Informational | Record as expected gap, move to next chunk. | 7.9 |
| 2104/2106/2158 | Farm connected/data | Informational | — | Log at INFO, no action. | 8.8 |
| Unknown (code < 2000) | Unclassified | Any | Fatal (default) | Log CRITICAL, mark subscription failed. | 8.8 |
| Unknown (code >= 2000) | Unclassified | Any | Informational (default) | Log INFO, continue. | 8.8 |
| `asyncio.QueueFull` | Consumer queue full | Bar delivery | — | Drop bar for that consumer, log WARNING. Other consumers unaffected. | 5.6 |
| `FeedCapacityError` | 100-line cap | subscribe() | — | Raise to caller. No subscription created. | 1.5 |
| `ConfigurationError` | Invalid aggregation target | TimeframeAggregator init | — | Raise at initialization time (fail-fast). | 3.2 |
| Cross-TF verification failure | Aggregated bar mismatch | TimeframeAggregator | — | Discard, re-aggregate from retained constituents. 2nd failure: CRITICAL log, pause strategies on instrument/timeframe. | 4.3, 4.4 |
| Staleness timeout (30s re-subscribe) | No recovery after re-subscribe | FeedManager | — | Escalate to gateway reconnection protocol. | 6.4 |
| Contract details timeout (30s) | No response from gateway | FeedManager | — | Log WARNING, fall back to US equity RTH (09:30–16:00 US/Eastern → UTC). | 9.5, 9.6 |

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☑ Closed Bars Only | PASS | BarAccumulator emits only on wall-clock timer fire. No partial bar access. FeedManager delivers only completed bars to consumer queues (Req 5.1). |
| ☑ 1-Minute Atomic Baseline | PASS | Bar period read from `BAR_PERIOD_SECONDS[config.data.base_bar_interval]`. Not hardcoded. Supports bar periods as low as 60s (Req 2.3). |
| ☑ UTC Normalization | PASS | All bar timestamps are UTC-aware `datetime` objects. Bar period open time computed from UTC-aligned boundaries (Req 2.11). |
| ☑ Contiguous Index | PASS | Contiguity assertion runs on every bar append to rolling window. Missing timestamps filled with placeholder bars (Req 5.2, 5.3). |
| ☐ Parquet Filename Metadata | N/A | Feature 4.3 does not write to Parquet. All data is in-memory. Historical Parquet is owned by `src/data/historical/`. |
| ☑ Cross-Timeframe Verification | PASS | `math.isclose(rel_tol=1e-10)` on all 5 OHLCV fields for every aggregated bar emission (Req 4.1, 4.2). |
| ☑ Staleness Guard | PASS | 2× base interval threshold during RTH. Periodic check every base interval. Auto-cancel + re-subscribe on detection (Req 6.1–6.9). |

## Risk & Execution Safety Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | PASS | Events arrive via registered asyncio.Queue from gateway dispatcher. Outbound calls (reqMktData, reqHistoricalData, etc.) are direct async method calls on the gateway. |
| ☐ 3-Policy Order Lifecycle | N/A | Feature 4.3 does not submit orders. |
| ☐ GTC Bracket Children | N/A | No order submission. |
| ☐ 10-Gate Risk Matrix | N/A | No order submission. This feature produces data consumed by risk gates. |
| ☐ Signal Freshness Windows | N/A | Signal freshness is Feature 5.1's concern. 4.3 provides the bar timestamps that 5.1 uses for freshness checks. |
| ☐ No-Fly Zone (Close) | N/A | No-fly enforcement is Feature 5.1/4.4. |
| ☑ Daily Strategy Wake | PASS | Daily bar emitted only after RTH session close (Req 11.2). Not visible during session (Req 11.1). Empty daily window at wake → delay delivery up to 120s (Req 11.4). |
| ☐ Write-Ahead Order Audit | N/A | No order submission. |
| ☐ PermId Tracking | N/A | No order tracking. |
| ☐ Decimal Money Path | N/A | No monetary calculations. Tick prices and OHLCV values are `float64` per the signal/indicator layer rules (`tech_constraints.md` §1). |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `asyncio.get_event_loop().call_later()` is platform-portable. No OS-specific code.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings) — N/A for this feature (no file I/O), but logging paths follow convention
- [x] SQLite for all persistence — N/A (all in-memory), no external DBs introduced
- [x] YAML for configuration — uses existing DataConfig, no new config files
- [x] asyncio for concurrency — wall-clock timers via `call_later`, periodic tasks via `create_task`, `asyncio.Semaphore` for gap-fill concurrency
- [x] Single-process architecture — all state in-memory per process, dual-process isolated
- [x] Direct Python imports for module communication — FeedManager composes BarAccumulator, TimeframeAggregator, GapFillCoordinator via constructor
- [x] File-based logging — `logging.getLogger(__name__)` with `[SYSTEM.DATA]` domain tag
- [x] Telegram for notifications — N/A (no notification from this feature; staleness/verification failures are logged, operator notification is Feature 6.1's concern)
- [x] Headless-capable — no GUI, no interactive prompts

### Complexity Budget
- [x] No abstract factory patterns — direct class instantiation only
- [x] No plugin discovery mechanisms — four concrete classes, no registry
- [x] No generic middleware chains — explicit callback function chaining
- [x] No event bus abstractions — direct asyncio.Queue fan-out
- [x] No ORM layers — no database in this feature
- [x] No multi-broker abstractions — gateway duck-typed as `Any`, but single implementation

---

## Test Boundary Design (Mock-First)

### External Boundary

The gateway is the sole external boundary. All gateway interactions are via the duck-typed `gateway` parameter on `FeedManager.__init__()`.

### What the Mock Replaces

```python
# MockGateway for all unit and integration tests
class MockGateway:
    """Minimal mock satisfying FeedManager's duck-typed gateway contract."""

    def __init__(self) -> None:
        self.consumers: dict[str, tuple[asyncio.Queue, frozenset[str]]] = {}
        self.market_data_calls: list[tuple] = []
        self.cancel_calls: list[int] = []
        self.historical_data_calls: list[tuple] = []
        self.contract_details_calls: list[tuple] = []

    def register_consumer(self, name, queue, event_types): ...
    def deregister_consumer(self, name): ...
    async def request_market_data(self, req_id, contract, generic_tick_list="", snapshot=False, regulatory_snapshot=False): ...
    async def cancel_market_data(self, req_id): ...
    async def request_historical_data(self, req_id, contract, end_date_time, duration_str, bar_size_setting, what_to_show, use_rth, format_date, keep_up_to_date): ...
    async def request_contract_details(self, req_id, contract): ...
```

### Response Shapes the Mock Must Simulate

- **Tick events**: Push `tick_price` and `tick_size` dicts directly into FeedManager's consumer queue
- **Contract details**: Push `contract_details` + `contract_details_end` with realistic `tradingHours` string (e.g. `"20240101:0930-1600;20240102:0930-1600"`)
- **Reconnection**: Push `reconnection_complete` with `resubscribed_count`
- **Historical data**: Push `historical_data` bars followed by `historical_data_end`
- **Errors**: Push `error` events with known IBKR codes (162, 354, 366)

### Test Tier Classification

| Tier | Scope | Marker |
|---|---|---|
| **Unit** | BarAccumulator (tick processing, timer fire, placeholder generation), TimeframeAggregator (fold, verification, constituent count), GapFillCoordinator (chunking logic, pacing), FeedManager (subscription lifecycle, reference counting, staleness detection, contiguity assertion, last-price cache) | None (default) |
| **Integration (mocked)** | Full flow: MockGateway → FeedManager → BarAccumulator → TimeframeAggregator → consumer queue. Reconnection → gap-fill → stitch → re-aggregate → verify → resume. | None (default) |
| **Integration (live)** | Real TWS connection → real tick stream → bar construction → verify against TWS's own 5-min bars. | `@pytest.mark.requires_tws` |

---

## Forward-Compatibility Check (§9a)

### Features that depend on 4.3 per Build Order:

| Feature | Dependency | How 4.3 Accommodates |
|---|---|---|
| **5.1 — Strategy Dispatcher & Computation Budget** | Consumes bar events from per-strategy queues. Needs `get_bar_window()` to build strategy DataFrame. | FeedManager fan-outs bar events to per-strategy bounded `asyncio.Queue(maxsize=1000)`. `get_bar_window()` returns `pd.DataFrame` with UTC DatetimeIndex. Bar event dict contains all fields 5.1 needs: `timeframe`, `con_id`, `timestamp`. The rolling window depth of `min_warmup_bars + 50` per consumer ensures strategies have sufficient history. |
| **4.4 — Execution Manager & Risk Gate** | Gate 8 (price cap guard) needs `get_last_price()` for current market price. | `get_last_price(con_id) -> float | None` returns the latest LAST tick price. Returns `None` if no subscription or no tick received. This is the exact interface Gate 8 needs. |
| **5.3 — Live Drift Monitor** | Needs bar history for live-vs-backtest comparison. | `get_bar_window(con_id, timeframe) -> pd.DataFrame` provides the rolling bar history needed for drift computation. |
| **5.4 — Kill Switch & Circuit Breakers** | Needs `get_last_price()` for mark-to-market drawdown calculation. | Same interface as 4.4. During RECONNECTING state, last-price cache retains pre-disconnect values (stale data preferred over no data for MtM — Req 10.6). |

No additional complexity introduced for forward-compatibility. The interfaces (`get_last_price`, `get_bar_window`, per-strategy queue delivery) are natural outputs of 4.3's own requirements.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*


### Redundancy Elimination

Before finalizing properties, consolidation of redundant criteria:

1. **Tick-to-bar OHLCV (2.1, 2.4, 2.5, 2.7)**: All sub-statements of the same fold — "open=first, high=max, low=min, close=last, volume=sum". Combined into **Property 1**.
2. **Aggregation fold + verification (3.1, 4.1, 4.2, AC-22)**: The fold IS the verification. `fold(constituents) == aggregated_bar` is the same test as "verify passes". Combined into **Property 4**.
3. **Emission count (3.3, 3.4)**: "No bar before N constituents" and "exactly 1 bar at N" are two halves of the same count property. Combined into **Property 5**.
4. **Inactive subscription → None (10.2, 10.4, AC-26, AC-27)**: All state that for an unsubscribed/cancelled conId, both get_last_price and get_last_price_time return None. Combined into **Property 13**.
5. **OHLCV invariant (AC-20)**: Applies universally to all emitted bars (base and aggregated). Standalone **Property 2**.
6. **Synthetic invariant (AC-21)**: Standalone **Property 3**.
7. **Reference count (1.1, 1.2, 1.3, 1.4)**: Subscribe increments, unsubscribe decrements, reqMktData calls = distinct conIds, cancelMktData calls when ref=0. Combined into **Property 8** (reference count consistency).
8. **No-RTH staleness (6.7) and no-RTH placeholder (2.10)**: Both about RTH gating but for different features — kept as separate properties.

---

### Property 1: Tick-to-Bar OHLCV Fold

*For any* non-empty sequence of `(price, size)` tick pairs received within a single bar period, the BarAccumulator SHALL emit a bar where: `open` equals the first price, `high` equals `max(prices)`, `low` equals `min(prices)`, `close` equals the last price, `volume` equals `sum(sizes)`, and `synthetic` equals `False`.

**Validates: Requirements 2.1, 2.4, 2.5, 2.7**

### Property 2: OHLCV Invariant — All Completed Bars

*For any* bar emitted by BarAccumulator or TimeframeAggregator (real or aggregated), the following relationships SHALL hold: `high >= max(open, close)`, `low <= min(open, close)`, and `volume >= 0.0`.

**Validates: Requirements 2.4, AC-20**

### Property 3: Synthetic Bar Invariant

*For any* bar with `synthetic == True` emitted by BarAccumulator or TimeframeAggregator, the bar SHALL satisfy: `volume == 0.0` AND `open == high == low == close`.

**Validates: Requirements 2.8, AC-21**

### Property 4: Aggregation Fold Round-Trip

*For any* list of N valid OHLCV base bars (where N is the required constituent count for a target timeframe), applying the deterministic OHLCV fold SHALL produce an aggregated bar where: `open == bars[0].open`, `high == max(b.high for b in bars)`, `low == min(b.low for b in bars)`, `close == bars[-1].close`, `volume == sum(b.volume for b in bars)`, and cross-timeframe verification using `math.isclose(rel_tol=1e-10)` SHALL pass for all 5 fields.

**Validates: Requirements 3.1, 4.1, 4.2, AC-22**

### Property 5: Aggregation Emission Count

*For any* target timeframe requiring N constituent base bars, feeding exactly K base bars into the TimeframeAggregator SHALL produce `floor(K / N)` aggregated bars. In particular, K < N produces zero, K == N produces exactly one, and K == 2N produces exactly two.

**Validates: Requirements 3.3, 3.4**

### Property 6: Synthetic Flag Propagation Through Aggregation

*For any* list of constituent base bars, the aggregated bar's `synthetic` flag SHALL equal `all(b.synthetic for b in constituents)` — True only if every constituent is synthetic, False if at least one is real.

**Validates: Requirements 3.8**

### Property 7: Placeholder Bar Generation

*For any* bar period where zero `tickPrice` LAST events were received AND a previous bar exists AND the current time is within RTH, the BarAccumulator SHALL emit a placeholder bar with OHLC all equal to the previous bar's close, `volume == 0.0`, and `synthetic == True`.

**Validates: Requirements 2.8, EC-1, AC-2**

### Property 8: Reference Count Consistency

*For any* sequence of `subscribe(conId, consumer_name)` and `unsubscribe(conId, consumer_name)` operations, the number of `reqMktData` calls to the gateway SHALL equal the number of distinct conIds that have been subscribed at least once, and the number of `cancelMktData` calls SHALL equal the number of distinct conIds whose reference count has dropped to zero.

**Validates: Requirements 1.1, 1.2, 1.3, 1.4, AC-3, AC-4**

### Property 9: Contiguity of Rolling Bar Window

*For any* non-empty rolling bar window for a (conId, timeframe) pair, the timestamps SHALL form a contiguous sequence with no gaps when tested against `pd.date_range(start, end, freq)`. That is, `expected.difference(actual)` is empty.

**Validates: Requirements 5.2, AC-12**

### Property 10: Rolling Window Eviction at Depth Limit

*For any* rolling bar window with depth limit D (= `min_warmup_bars + 50`), after appending D+1 bars, the window SHALL contain exactly D bars, and the oldest bar SHALL be the second bar that was appended (first evicted).

**Validates: Requirements 5.5, NFR-2, AC-13**

### Property 11: Bar Window Round-Trip

*For any* bar appended to a rolling window, calling `get_bar_window(con_id, timeframe)` SHALL return a DataFrame containing that bar's OHLCV data at the bar's timestamp in the DatetimeIndex.

**Validates: Requirements 5.7, AC-23**

### Property 12: Last-Price Tracks Most Recent Tick

*For any* sequence of `tickPrice` LAST events for a subscribed conId, `get_last_price(conId)` SHALL return the price from the most recently received event in that sequence.

**Validates: Requirements 10.1, 10.2, AC-15**

### Property 13: Last-Price Eviction on Full Unsubscribe

*For any* conId that previously had ticks, after all consumers unsubscribe (ref count reaches 0), both `get_last_price(conId)` and `get_last_price_time(conId)` SHALL return `None`.

**Validates: Requirements 10.4, 10.5, AC-26, AC-27**

### Property 14: Staleness Detection Within RTH

*For any* active feed during RTH, if no tick is received for a duration exceeding `2 × base_bar_period_seconds`, the staleness check SHALL mark the feed as stale.

**Validates: Requirements 6.1, 6.2, AC-9**

### Property 15: No Staleness Detection Outside RTH

*For any* active feed outside RTH, zero ticks for any duration SHALL NOT trigger staleness detection.

**Validates: Requirements 6.7, EC-11**

### Property 16: No Placeholder Bars Outside RTH

*For any* zero-tick bar period outside RTH when `allow_outside_rth` is `False`, the BarAccumulator SHALL NOT emit a bar.

**Validates: Requirements 2.10, AC-14**

### Property 17: Gap-Fill Chunk Count

*For any* gap duration D exceeding `MAX_DURATION_MAP[base_bar_interval]`, the GapFillCoordinator SHALL split the gap into `ceil(D / max_duration)` chunks, each with duration ≤ `max_duration`.

**Validates: Requirements 7.5, AC-19**

### Property 18: Gap-Fill Deduplication Preserves Cache

*For any* set of recovered bars that share timestamps with existing cached bars, the deduplication step SHALL preserve the cached version (existing bars take precedence) and insert only genuinely new timestamps.

**Validates: Requirements 7.6, EC-8**

### Property 19: Gap-Fill Alphabetical Processing Order

*For any* set of contracts requiring gap-fill, the GapFillCoordinator SHALL process them in alphabetical order by symbol.

**Validates: Requirements 7.11**

### Property 20: Consumer Queue Isolation on Overflow

*For any* set of N consumer queues where one queue is full, bar delivery SHALL succeed for the remaining N−1 consumers and produce a WARNING log for the full queue only.

**Validates: Requirements 5.6, AC-15, EC-15**

### Property 21: Invalid Bar Rejection by Aggregator

*For any* base bar with NaN, Inf, or negative prices, or where `high < low`, the TimeframeAggregator SHALL discard the bar without corrupting the aggregation buffer.

**Validates: Requirements 3.10, AC-25, EC-20**

### Property 22: Bar Timestamp Alignment

*For any* completed bar emitted by BarAccumulator, the timestamp SHALL be aligned to a clock-rounded bar period boundary (bar periods divide evenly from midnight UTC for intraday intervals).

**Validates: Requirements 2.6, 2.11, AC-17**

### Property 23: Constituent Count Validation at Init

*For any* aggregation target that is not an exact integer multiple of the base bar interval (for intraday targets), or where RTH minutes is not an exact integer multiple of the base bar minutes (for daily target), the TimeframeAggregator SHALL raise `ConfigurationError` at initialization time.

**Validates: Requirements 3.2**

---

## Testing Strategy

### Property-Based Testing

This feature is highly suitable for property-based testing. The core logic is pure computation (OHLCV fold, tick accumulation, contiguity checks, placeholder generation, reference counting) with clear input/output behavior and large input spaces.

**Library**: `hypothesis` (already used in the project)

**Configuration**: Minimum 100 iterations per property test.

**Tag format**: `Feature: live-market-data-feed-bar-aggregator, Property {number}: {property_text}`

Each of the 23 correctness properties above maps to a single property-based test.

### Key Hypothesis Strategies

```python
# Bar generation
@st.composite
def valid_ohlcv_bar(draw, timeframe="5 mins"):
    """Generate a valid OHLCV bar dict."""
    base = draw(st.floats(min_value=1.0, max_value=10000.0, allow_nan=False, allow_infinity=False))
    spread = draw(st.floats(min_value=0.0, max_value=base * 0.1, allow_nan=False, allow_infinity=False))
    high = base + spread
    low = base - spread
    open_ = draw(st.floats(min_value=low, max_value=high, allow_nan=False, allow_infinity=False))
    close = draw(st.floats(min_value=low, max_value=high, allow_nan=False, allow_infinity=False))
    volume = draw(st.floats(min_value=0.0, max_value=1e9, allow_nan=False, allow_infinity=False))
    synthetic = draw(st.booleans())
    ...

# Tick sequence generation
@st.composite
def tick_sequence(draw, min_ticks=1, max_ticks=100):
    """Generate a sequence of (price, size) pairs."""
    n = draw(st.integers(min_value=min_ticks, max_value=max_ticks))
    prices = draw(st.lists(
        st.floats(min_value=0.01, max_value=10000.0, allow_nan=False, allow_infinity=False),
        min_size=n, max_size=n,
    ))
    sizes = draw(st.lists(
        st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False),
        min_size=n, max_size=n,
    ))
    return list(zip(prices, sizes))

# Subscribe/unsubscribe operation sequences
@st.composite
def subscription_operations(draw, max_conids=10, max_ops=50):
    """Generate a sequence of (subscribe, conId, consumer) / (unsubscribe, conId, consumer) operations."""
    ...
```

### Unit Test Coverage

| Component | Unit Tests | Focus |
|---|---|---|
| BarAccumulator | Tick processing, timer fire, placeholder, flush, pause/resume, first bar after startup (TD-5) | Properties 1, 2, 3, 7, 16, 22 |
| TimeframeAggregator | Fold, verification, emission count, passthrough, synthetic propagation, invalid bar rejection, constituent count validation | Properties 4, 5, 6, 21, 23 |
| FeedManager | Subscription lifecycle, reference counting, last-price cache, staleness, contiguity, bar delivery, queue overflow | Properties 8, 9, 10, 11, 12, 13, 14, 15, 20 |
| GapFillCoordinator | Chunk computation, pacing, deduplication, alphabetical ordering | Properties 17, 18, 19 |
| Gateway methods (Task 0) | Precondition checks, rate limiter acquisition, EClient delegation | Example-based unit tests |

### Integration Tests (Mocked Gateway)

| Scenario | Covers |
|---|---|
| Full tick-to-aggregated-bar flow | Subscribe → receive ticks → base bar → aggregate → verify → deliver to consumer queue |
| Reconnection → gap-fill → re-aggregate → resume | connection_closed → reconnection_complete → gap-fill all contracts → stitch → re-aggregate → resume strategies |
| Staleness → cancel → re-subscribe → recovery | No ticks during RTH → staleness detected → cancel + re-subscribe → ticks arrive → recovery |
| Multiple consumers same contract different timeframes | One base feed, one accumulator, multiple aggregators, correct routing per timeframe |
| 100-feed cap enforcement | 100 subscriptions succeed, 101st raises FeedCapacityError |
| Daily bar visibility | Yesterday's bar visible, today's in-progress bar NOT visible |

### Integration Tests (Live Connection — Deferred)

| Test | Marker |
|---|---|
| Real tick stream → bar construction → compare with TWS 5-min bars | `@pytest.mark.requires_tws` |
| Real reconnection (TWS restart) → gap-fill → bar continuity | `@pytest.mark.requires_tws` |
| Real contract details → RTH parsing → placeholder timing | `@pytest.mark.requires_tws` |
