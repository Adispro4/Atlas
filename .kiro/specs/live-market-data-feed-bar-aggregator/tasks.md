# Implementation Plan: Live Market Data Feed & Bar Aggregator (Feature 4.3)

## Overview

Leaf-first implementation of the Live Market Data Feed & Bar Aggregator, converting streaming IBKR tick data into completed OHLCV bars at configurable timeframes with multi-timeframe aggregation, cross-timeframe verification, staleness detection, and reconnection gap-fill. Layer 0 adds two gateway prerequisite outbound methods (`request_historical_data`, `request_contract_details`) to `IBKRGateway` in `src/gateway/gateway.py`, following the exact same `_check_outbound_preconditions()` + `_acquire_rate_limit()` + `EClient.method()` pattern as existing `request_market_data()`. It also adds an `import-linter` contract for `src.data.live` and creates the `src/data/live/` package scaffold with `__init__.py`. Layer 1 builds the two leaf modules with zero FeedManager dependency: `BarAccumulator` in `src/data/live/bar_accumulator.py` (tick-to-bar construction, wall-clock timers via `asyncio.get_event_loop().call_later()`, placeholder bar generation, pause/resume/flush lifecycle) and `TimeframeAggregator` in `src/data/live/aggregator.py` (deterministic OHLCV fold, constituent count validation at init, cross-timeframe verification via `math.isclose(rel_tol=1e-10)`, synthetic flag propagation, invalid bar rejection, daily bar visibility). Unit tests and property-based tests (Hypothesis) validate Properties 1–7, 16, 21–23 from the design document. Layer 2 builds `GapFillCoordinator` in `src/data/live/gap_fill.py` and the `GapFillResult` frozen dataclass — chunking logic against `MAX_DURATION_MAP`, 11-second pacing via `await asyncio.sleep(11)`, 6-concurrent semaphore, alphabetical processing, deduplication at stitch boundaries. Property-based tests validate Properties 17–19. Layer 3 builds `FeedManager` in `src/data/live/feed_manager.py` — the central orchestrator composing BarAccumulator, TimeframeAggregator, and GapFillCoordinator. It implements subscription lifecycle with reference-counted deduplication, `FeedCapacityError` at the 100-line cap (CT-04), consumer registration on gateway via duck-typed DI, event loop consuming from its registered `asyncio.Queue`, tick routing by `req_id`, staleness detection with 2× base interval threshold during RTH, bar delivery with contiguity assertion, rolling window management with depth `min_warmup_bars + 50`, last-price cache, RTH determination via `parse_trading_hours()`, and daily bar visibility. Property-based tests validate Properties 8–15 and 20. Layer 4 finalizes `src/data/live/__init__.py` exports, adds mocked-gateway integration tests (full tick-to-bar-to-aggregated flow, reconnection+gap-fill+re-aggregate, staleness+recovery, multi-consumer routing, 100-feed cap, daily bar visibility), deferred live-connection test stubs (`@pytest.mark.requires_tws`), and runs the final verification gate (full test suite, ruff, import-linter, coverage).

## Tasks

- [x] 1. Layer 0 — Gateway prerequisites and package scaffold
  - [x] 1.1 Add `request_historical_data()` method to `IBKRGateway`
    - Add `async def request_historical_data()` to `IBKRGateway` class body in `src/gateway/gateway.py`
    - Follow exact same pattern as existing `request_market_data()`: call `self._check_outbound_preconditions("request_historical_data")`, `await self._acquire_rate_limit()`, then delegate to `EClient.reqHistoricalData()`
    - Parameters: `req_id: int`, `contract: Any`, `end_date_time: str`, `duration_str: str`, `bar_size_setting: str`, `what_to_show: str`, `use_rth: int`, `format_date: int`, `keep_up_to_date: bool`
    - Pass `chartOptions=[]` as final argument to `EClient.reqHistoricalData()` per `data_pipeline.md` §16
    - Do NOT store subscription record (unlike `request_market_data`) — historical requests are one-shot, not persistent
    - Do NOT add to `src/gateway/__init__.py` `__all__` — accessed via injected gateway object, not package-level import
    - _Requirements: 12.1_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `request_contract_details()` method to `IBKRGateway`
    - Add `async def request_contract_details()` to `IBKRGateway` class body in `src/gateway/gateway.py`
    - Same precondition + rate limit pattern: `self._check_outbound_preconditions("request_contract_details")`, `await self._acquire_rate_limit()`
    - Parameters: `req_id: int`, `contract: Any`
    - Delegate to `EClient.reqContractDetails(self, req_id, contract)`
    - Do NOT add to `src/gateway/__init__.py` `__all__` — accessed via injected gateway object
    - _Requirements: 12.2_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Low

  - [x]* 1.3 Write unit tests for `request_historical_data()` and `request_contract_details()`
    - Create tests in `tests/unit/gateway/test_gateway_outbound.py` (or append to existing outbound test file)
    - Test `request_historical_data()`: verify `_check_outbound_preconditions` is called with `"request_historical_data"`, `_acquire_rate_limit` is awaited, `EClient.reqHistoricalData` is called with correct parameter passthrough and `chartOptions=[]`
    - Test `request_historical_data()` when gateway is disconnected: raises `IBKRConnectionError` (precondition check)
    - Test `request_historical_data()` when kill switch is active: raises `IBKRConnectionError` (precondition check)
    - Test `request_contract_details()`: verify `_check_outbound_preconditions` is called with `"request_contract_details"`, `_acquire_rate_limit` is awaited, `EClient.reqContractDetails` is called with correct parameters
    - Test `request_contract_details()` when gateway is disconnected: raises `IBKRConnectionError`
    - All tests use the existing `MockGateway` / mock EClient pattern from Feature 4.1 tests
    - _Requirements: 12.1, 12.2, 12.3_
    - **Files Modified**: `tests/unit/gateway/test_gateway_outbound.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_outbound.py -v`
    - **Estimated Complexity**: Medium

  - [x] 1.4 Create `src/data/live/` package scaffold and `__init__.py`
    - Create `src/data/live/__init__.py` with placeholder module docstring and empty `__all__: list[str] = []` (will be finalized in Layer 4)
    - Create `tests/unit/data/__init__.py` if it does not exist
    - Create `tests/unit/data/live/__init__.py` directory and init file
    - Create `tests/integration/data/__init__.py` if it does not exist
    - Create `tests/integration/data/live/__init__.py` directory and init file
    - _Requirements: NFR-5, NFR-7_
    - **Files Modified**: `src/data/live/__init__.py`, `tests/unit/data/live/__init__.py`, `tests/integration/data/live/__init__.py`
    - **Dependencies**: None (leaf infrastructure)
    - **Testing Criteria**: `python -c "import src.data.live"`
    - **Estimated Complexity**: Low

  - [x] 1.5 Add `import-linter` contract for `src.data.live`
    - Add `[[tool.importlinter.contracts]]` entry to `pyproject.toml`: `name = "data.live must not import gateway or execution"`, `type = "forbidden"`, `source_modules = ["src.data.live"]`, `forbidden_modules = ["src.gateway", "src.execution"]`
    - This enforces the architecture rule that `src/data/live/` receives the gateway via DI (duck-typed `Any`), never direct import
    - _Requirements: NFR-5, Req 8.6_
    - **Files Modified**: `pyproject.toml`
    - **Dependencies**: Task 1.4 must be complete
    - **Testing Criteria**: `lint-imports`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/gateway/gateway.py` (zero violations), `pytest tests/unit/gateway/ -x --tb=short` (zero regressions), `lint-imports` (zero violations), and `python -c "import src.data.live"` (import succeeds).

- [x] 3. Layer 1 — Leaf modules (zero FeedManager dependency)
  - [x] 3.1 Implement `BarAccumulator` class in `src/data/live/bar_accumulator.py`
    - Create `src/data/live/bar_accumulator.py` with the full `BarAccumulator` class per the design document
    - Define module-level constants: `TICK_TYPE_LAST: int = 4`, `TICK_TYPE_LAST_SIZE: int = 5`
    - Constructor: accept `con_id: int`, `symbol: str`, `bar_period_seconds: int`, `on_bar_completed: Callable[[int, dict[str, Any]], None]`, `loop: asyncio.AbstractEventLoop`, and keyword-only `allow_outside_rth: bool = False`, `is_within_rth: Callable[[int, datetime], bool] | None = None`
    - `on_tick_price(price: float, utc_now: datetime)`: update in-progress bar's open (first tick only), high (`max`), low (`min`), close; track `_has_ticks = True`
    - `on_tick_price()` SHALL guard against non-finite prices: if `not math.isfinite(price) or price <= 0.0`, log WARNING with domain tag `[SYSTEM.DATA]` and return without modifying bar state. Defense-in-depth per NFR-3 (no data corruption).
    - `on_tick_size(size: float)`: add to accumulated volume
    - `on_tick_size()` SHALL guard against non-finite sizes: if `not math.isfinite(size) or size < 0.0`, log WARNING with domain tag `[SYSTEM.DATA]` and return without modifying volume. Defense-in-depth per NFR-3.
    - `start()`: compute offset to next bar boundary (clock-rounded alignment from midnight UTC), schedule first `call_later` via `self._loop.call_later()`
    - `stop()`: cancel pending timer, flush partial bar if ticks received (Req 2.13)
    - `pause()`: cancel timer, preserve state, set `_paused = True`
    - `resume()`: reset in-progress bar, restart timer chain
    - `_on_timer_fire()`: emit completed bar (synthetic=False if ticks, synthetic=True placeholder if no ticks but previous bar exists and within RTH), reset state, schedule next timer. Skip placeholder if no previous bar (first bar after startup, log WARNING). Skip placeholder outside RTH when `allow_outside_rth=False`.
    - Bar dict format: `{"type": "bar", "con_id": int, "symbol": str, "timeframe": str, "timestamp": datetime, "open": float, "high": float, "low": float, "close": float, "volume": float, "synthetic": bool}`
    - Internal assertions before emission: `high >= max(open, close)`, `low <= min(open, close)`, `volume >= 0.0`, `timestamp` is UTC-aware
    - Properties: `last_completed_bar -> dict[str, Any] | None`, `has_previous_bar -> bool`
    - Log synthetic bars at DEBUG with domain tag `[SYSTEM.DATA]` (Req 2.14)
    - Read `bar_period_seconds` from constructor parameter (not hardcoded) — supports periods as low as 60s (Req 2.3)
    - Module-level `__all__ = ["BarAccumulator", "TICK_TYPE_LAST", "TICK_TYPE_LAST_SIZE"]`
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 2.12, 2.13, 2.14, NFR-1, NFR-3_
    - **Files Modified**: `src/data/live/bar_accumulator.py`
    - **Dependencies**: Task 1.4 must be complete
    - **Testing Criteria**: `ruff check src/data/live/bar_accumulator.py`
    - **Estimated Complexity**: High

  - [x] 3.2 Write unit tests for `BarAccumulator`
    - Create `tests/unit/data/live/test_bar_accumulator.py`
    - Test single tick → timer fire → completed bar with correct OHLCV (open=close=tick price, volume=tick size, synthetic=False)
    - Test multiple ticks → timer fire → bar with correct open (first), high (max), low (min), close (last), volume (sum)
    - Test zero ticks + previous bar exists + within RTH → synthetic placeholder (OHLC=prev close, volume=0.0, synthetic=True)
    - Test zero ticks + no previous bar (first bar) → skip placeholder, log WARNING
    - Test zero ticks + outside RTH + `allow_outside_rth=False` → no bar emitted (Req 2.10)
    - Test zero ticks + outside RTH + `allow_outside_rth=True` → synthetic placeholder emitted
    - Test only `tickSize` events (no `tickPrice`) → treated as zero-tick period, synthetic placeholder (EC-19)
    - Test `start()` aligns to bar boundary (e.g., start at :02:30 with 5-min bars → first fire at :05:00)
    - Test `stop()` flushes partial bar with ticks as completed bar (Req 2.13)
    - Test `stop()` with no ticks → no emission
    - Test `pause()` cancels timer, `resume()` restarts timer chain
    - Test bar timestamp is bar period open time (start of period boundary, UTC-aware)
    - Test bar period supports 60 seconds (Req 2.3)
    - Test tick arriving at exact bar boundary timestamp → tick belongs to new bar period, previous bar closed with prior state (EC-3)
    - Test OHLCV invariants: `high >= max(open, close)`, `low <= min(open, close)`, `volume >= 0.0` on all emitted bars
    - Test `last_completed_bar` returns most recently emitted bar
    - Test `has_previous_bar` returns False initially, True after first emission
    - Test `on_tick_price()` with NaN → WARNING logged, bar state unchanged
    - Test `on_tick_price()` with Inf → WARNING logged, bar state unchanged
    - Test `on_tick_price()` with negative price → WARNING logged, bar state unchanged
    - Test `on_tick_price()` with zero price → WARNING logged, bar state unchanged
    - Test `on_tick_size()` with NaN → WARNING logged, volume unchanged
    - Test `on_tick_size()` with negative size → WARNING logged, volume unchanged
    - Test callback invocation: `on_bar_completed(con_id, bar_dict)` called exactly once per timer fire
    - All tests mock `asyncio.AbstractEventLoop` with `call_later` capturing callback + delay
    - _Requirements: 2.1, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 2.13, 2.14, EC-1, EC-2, EC-3, EC-4, EC-19_
    - **Files Modified**: `tests/unit/data/live/test_bar_accumulator.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_bar_accumulator.py -v`
    - **Estimated Complexity**: High

  - [x]* 3.3 Write property tests for BarAccumulator (Properties 1, 2, 3, 7, 16, 22)
    - **Property 1: Tick-to-Bar OHLCV Fold** — for any non-empty sequence of `(price, size)` tick pairs within a single bar period, the emitted bar SHALL have `open` equals first price, `high` equals max(prices), `low` equals min(prices), `close` equals last price, `volume` equals sum(sizes), `synthetic` equals False.
    - **Property 2: OHLCV Invariant — All Completed Bars** — for any bar emitted by BarAccumulator, `high >= max(open, close)`, `low <= min(open, close)`, and `volume >= 0.0`.
    - **Property 3: Synthetic Bar Invariant** — for any bar with `synthetic == True`, `volume == 0.0` AND `open == high == low == close`.
    - **Property 7: Placeholder Bar Generation** — for any zero-tick bar period with a previous bar and within RTH, emit placeholder with OHLC=prev close, volume=0.0, synthetic=True.
    - **Property 16: No Placeholder Bars Outside RTH** — for any zero-tick bar period outside RTH when `allow_outside_rth=False`, no bar emitted.
    - **Property 22: Bar Timestamp Alignment** — for any completed bar, the timestamp is aligned to a clock-rounded bar period boundary (divides evenly from midnight UTC).
    - Tag each test: `# Feature: live-market-data-feed-bar-aggregator, Property N: Title`
    - Use Hypothesis strategies: `tick_sequence` generating `(price, size)` pairs with `st.floats(min_value=0.01, max_value=10000.0)` for prices and `st.floats(min_value=0.0, max_value=1e6)` for sizes
    - Minimum 100 examples, `deadline=None`
    - _Requirements: 2.1, 2.4, 2.5, 2.7, 2.8, 2.10, 2.11, AC-20, AC-21_
    - **Files Modified**: `tests/unit/data/live/test_bar_accumulator_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_bar_accumulator_properties.py -v`
    - **Estimated Complexity**: High

  - [x] 3.4 Implement `TimeframeAggregator` class in `src/data/live/aggregator.py`
    - Create `src/data/live/aggregator.py` with the full `TimeframeAggregator` class per the design document
    - Constructor: accept `con_id: int`, `symbol: str`, `base_bar_interval: str`, `aggregation_targets: list[str]`, `rth_session_minutes: float`, `on_aggregated_bar: Callable[[int, str, dict[str, Any]], None]`, `on_verification_failure: Callable[[int, str, str], None]`
    - At `__init__` time: validate all targets are in `VALID_BAR_SIZES`, compute `constituents_needed[target]` using `BAR_PERIOD_SECONDS[target] // BAR_PERIOD_SECONDS[base]` for intraday, `round(rth_session_minutes / BAR_SIZE_MINUTES[base])` for `"1 day"`. Raise `ConfigurationError` if target period is not an exact integer multiple of base period (or RTH not exact multiple for daily).
    - `on_base_bar(bar: dict[str, Any])`: validate bar (discard NaN/Inf/negative/high<low with WARNING), detect out-of-order bars (discard with WARNING), for each target: if target==base pass through directly, else append to constituent buffer, if buffer full → fold → verify → emit
    - `_fold(constituents: list[dict])`: deterministic OHLCV fold — `open=constituents[0]["open"]`, `high=max(b["high"])`, `low=min(b["low"])`, `close=constituents[-1]["close"]`, `volume=sum(b["volume"])`, `timestamp=constituents[0]["timestamp"]`, `synthetic=all(b["synthetic"])`
    - `_verify(aggregated, constituents)`: verify all 5 OHLCV fields with `math.isclose(rel_tol=1e-10)`. On failure: log CRITICAL, discard, re-aggregate from retained constituents. On 2nd failure: CRITICAL log, discard constituents, call `on_verification_failure` callback
    - `reset_buffers()`: clear all aggregation buffers (for gap-fill re-aggregation)
    - Property: `is_daily_bar_in_progress -> bool`
    - Retain constituent bars in memory until aggregated bar passes verification (Req 4.5)
    - Module-level `__all__ = ["TimeframeAggregator"]`
    - Import from `src/core/const` (`BAR_PERIOD_SECONDS`, `BAR_SIZE_MINUTES`, `RTH_MINUTES_PER_DAY`, `VALID_BAR_SIZES`), from `src/core/errors` (`ConfigurationError`), from `math` (`isclose`)
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, 3.10, 4.1, 4.2, 4.3, 4.4, 4.5, 11.1, 11.2_
    - **Files Modified**: `src/data/live/aggregator.py`
    - **Dependencies**: Task 1.4 must be complete
    - **Testing Criteria**: `ruff check src/data/live/aggregator.py`
    - **Estimated Complexity**: High

  - [x] 3.5 Write unit tests for `TimeframeAggregator`
    - Create `tests/unit/data/live/test_aggregator.py`
    - Test constructor validates targets in `VALID_BAR_SIZES` — invalid target raises `ConfigurationError`
    - Test constructor rejects target that is not exact multiple of base (e.g., base="5 mins", target="7 mins") with `ConfigurationError`
    - Test constituent count computation: base="5 mins" → 15-min needs 3, 1-hour needs 12, 4-hour needs 48, 1-day needs 78 (390/5)
    - Test feeding exactly N base bars for a 15-min target produces exactly 1 aggregated bar
    - Test feeding N-1 base bars produces zero aggregated bars
    - Test feeding 2N base bars produces exactly 2 aggregated bars
    - Test aggregated bar OHLCV matches deterministic fold: open=first open, high=max(highs), low=min(lows), close=last close, volume=sum(volumes)
    - Test aggregated bar timestamp equals first constituent's timestamp
    - Test `synthetic` flag: all synthetic constituents → aggregated `synthetic=True`; one real constituent → `synthetic=False`
    - Test base-equals-target passthrough: when target matches base, bars pass through directly without buffering
    - Test cross-timeframe verification passes with `math.isclose(rel_tol=1e-10)`
    - Test verification failure → CRITICAL log, discard, re-aggregate. 2nd failure → CRITICAL log, call `on_verification_failure` callback
    - Test invalid bar rejection: NaN price → WARNING + discard without corrupting buffer
    - Test invalid bar rejection: Inf price → WARNING + discard
    - Test invalid bar rejection: negative price → WARNING + discard
    - Test invalid bar rejection: `high < low` → WARNING + discard
    - Test out-of-order bar → WARNING + discard
    - Test `reset_buffers()` clears all aggregation state
    - Test `is_daily_bar_in_progress` returns True when daily buffer has partial constituents, False when empty
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, 3.10, 4.1, 4.2, 4.3, 4.4, 4.5, 11.1, 11.2, EC-10, EC-20, AC-6, AC-7, AC-8, AC-25_
    - **Files Modified**: `tests/unit/data/live/test_aggregator.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_aggregator.py -v`
    - **Estimated Complexity**: High

  - [x]* 3.6 Write property tests for TimeframeAggregator (Properties 4, 5, 6, 21, 23)
    - **Property 4: Aggregation Fold Round-Trip** — for any list of N valid OHLCV base bars, the fold produces an aggregated bar where open=bars[0].open, high=max(highs), low=min(lows), close=bars[-1].close, volume=sum(volumes), and cross-timeframe verification passes for all 5 fields with `math.isclose(rel_tol=1e-10)`.
    - **Property 5: Aggregation Emission Count** — for any target needing N constituents, feeding K base bars produces exactly `floor(K / N)` aggregated bars.
    - **Property 6: Synthetic Flag Propagation Through Aggregation** — aggregated `synthetic` equals `all(b.synthetic for b in constituents)`.
    - **Property 21: Invalid Bar Rejection by Aggregator** — for any base bar with NaN, Inf, negative prices, or high < low, the aggregator discards it without corrupting the buffer.
    - **Property 23: Constituent Count Validation at Init** — for any target that is not an exact integer multiple of the base, `ConfigurationError` is raised at init.
    - Tag each test: `# Feature: live-market-data-feed-bar-aggregator, Property N: Title`
    - Use Hypothesis `@st.composite` strategy `valid_ohlcv_bar` generating bars with valid OHLCV relationships
    - Minimum 100 examples, `deadline=None`
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.8, 3.10, 4.1, 4.2, AC-22, AC-25_
    - **Files Modified**: `tests/unit/data/live/test_aggregator_properties.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_aggregator_properties.py -v`
    - **Estimated Complexity**: High

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/data/live/bar_accumulator.py src/data/live/aggregator.py` (zero violations), `pytest tests/unit/data/live/test_bar_accumulator.py tests/unit/data/live/test_bar_accumulator_properties.py tests/unit/data/live/test_aggregator.py tests/unit/data/live/test_aggregator_properties.py -v` (100% pass rate).

- [x] 5. Checkpoint — Gateway prerequisites, package scaffold, and leaf modules complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/ -x --tb=short`

- [x] 6. Layer 2 — GapFillCoordinator (depends on Layer 1 concepts, no FeedManager dependency)
  - [x] 6.1 Implement `GapFillCoordinator` class in `src/data/live/gap_fill.py`
    - Create `src/data/live/gap_fill.py` with the full `GapFillCoordinator` and `GapFillResult` classes per the design document
    - `GapFillResult`: `@dataclass(frozen=True)` with fields `total_contracts: int`, `succeeded: int`, `failed: int`, `failed_contracts: list[str]`, `elapsed_seconds: float`
    - `GapFillRequest`: `@dataclass(frozen=True)` with fields `con_id: int`, `symbol: str`, `contract: Any`, `last_bar_timestamp: datetime | None`. Defined in `gap_fill.py`. Decouples the coordinator from FeedManager's internal `_FeedSubscription` type.
    - Constructor: accept `gateway: Any` (duck-typed), `context: LiveContext`, `base_bar_interval: str`
    - `fill_gaps(requests: list[GapFillRequest], on_bars_recovered) -> GapFillResult`: iterate requests alphabetically by symbol, call `_fill_single_contract()` for each, collect results, log INFO summary at completion (Req 7.13)
    - `_fill_single_contract(con_id, symbol, contract, gap_start, gap_end, on_bars_recovered) -> bool`: compute gap duration, chunk if exceeds `MAX_DURATION_MAP[base_bar_interval]` (walk backwards from `gap_end`), call `_request_chunk()` per chunk with 11-second pacing (`await asyncio.sleep(11)` per Req 7.3), enforce `asyncio.Semaphore(6)` (Req 7.4), stitch bars via `on_bars_recovered` callback, return True on success, False on failure after retries
    - `_request_chunk(req_id, contract, end_dt, duration_str) -> list[dict]`: await `gateway.request_historical_data()`, collect bars via `on_historical_data` events keyed by `req_id`, wait for `on_historical_data_end` via `asyncio.Event`, handle error events per `IBKR_ERROR_POLICIES` (Req 7.9)
    - `on_historical_data(event)`: buffer bar by `req_id`
    - `on_historical_data_end(event)`: signal completion for `req_id`
    - `on_error(event)`: handle per `IBKR_ERROR_POLICIES` — code 162: wait 60s, retry once; code 321: wait 30s, retry up to 3; code 366: record as expected gap, continue
    - Import from `src/core/const` (`MAX_DURATION_MAP`, `DURATION_STR_MAP`, `BAR_PERIOD_SECONDS`), from `src/core/errors` (`IBKR_ERROR_POLICIES`)
    - Module-level `__all__ = ["GapFillCoordinator", "GapFillRequest", "GapFillResult"]`
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9, 7.10, 7.11, 7.12, 7.13, NFR-4_
    - **Files Modified**: `src/data/live/gap_fill.py`
    - **Dependencies**: Task 1.4 must be complete
    - **Testing Criteria**: `ruff check src/data/live/gap_fill.py`
    - **Estimated Complexity**: High

  - [x] 6.2 Write unit tests for `GapFillCoordinator`
    - Create `tests/unit/data/live/test_gap_fill.py`
    - Test `GapFillResult` frozen dataclass immutability and field access
    - Test gap computation: last bar at 10:00, current time 10:30 → gap is 30 minutes
    - Test single-chunk gap (within `MAX_DURATION_MAP` limit): one `request_historical_data` call, bars returned, callback invoked
    - Test multi-chunk gap exceeding max duration: correct number of chunks, walking backwards from gap end
    - Test 11-second pacing: mock `asyncio.sleep` called with `11` between successive requests
    - Test 6-concurrent semaphore: with >6 contracts, at most 6 concurrent requests
    - Test alphabetical ordering: contracts processed in symbol alphabetical order (Req 7.11)
    - Test deduplication at stitch boundary: recovered bar with timestamp matching cached bar → cached version preserved (EC-8)
    - Test error code 162 handling: wait 60s, retry once. 2nd failure → skip chunk
    - Test error code 321 handling: wait 30s, retry up to 3. Final failure → mark contract failed
    - Test error code 366 handling: record as expected gap, move to next chunk
    - Test fatal error (e.g., code 354): log CRITICAL, mark contract failed, proceed with remaining contracts
    - Test completion summary: INFO log with total/succeeded/failed/elapsed
    - Test gap-fill blocks strategy resumption until all contracts processed (Req 7.8)
    - Test contract gap-fill failure: CRITICAL log, that contract's strategies remain paused (Req 7.9)
    - All tests use `MockGateway` with canned `historical_data` and `historical_data_end` responses
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.8, 7.9, 7.10, 7.11, 7.12, 7.13, EC-7, EC-8, EC-13, EC-14, AC-10, AC-11, AC-19_
    - **Files Modified**: `tests/unit/data/live/test_gap_fill.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_gap_fill.py -v`
    - **Estimated Complexity**: High

  - [x]* 6.3 Write property tests for GapFillCoordinator (Properties 17, 18, 19)
    - **Property 17: Gap-Fill Chunk Count** — for any gap duration D exceeding `MAX_DURATION_MAP[base_bar_interval]`, the coordinator SHALL split into `ceil(D / max_duration)` chunks, each ≤ max_duration.
    - **Property 18: Gap-Fill Deduplication Preserves Cache** — for any set of recovered bars sharing timestamps with cached bars, deduplication preserves cached versions and inserts only new timestamps.
    - **Property 19: Gap-Fill Alphabetical Processing Order** — for any set of contracts, the coordinator processes them in alphabetical order by symbol.
    - Tag each test: `# Feature: live-market-data-feed-bar-aggregator, Property N: Title`
    - Use Hypothesis to generate gap durations, bar timestamp sets, and symbol lists
    - Minimum 100 examples, `deadline=None`
    - _Requirements: 7.5, 7.6, 7.11, AC-19_
    - **Files Modified**: `tests/unit/data/live/test_gap_fill_properties.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_gap_fill_properties.py -v`
    - **Estimated Complexity**: Medium

- [x] 7. Verify Layer 2
  - Ensure all checks pass: `ruff check src/data/live/gap_fill.py` (zero violations), `pytest tests/unit/data/live/test_gap_fill.py tests/unit/data/live/test_gap_fill_properties.py -v` (100% pass rate).

- [x] 8. Layer 3 — FeedManager (orchestrator, depends on all Layer 1–2 components)
  - [x] 8.1 Implement `FeedManager` class — core structure, subscription lifecycle, and `FeedCapacityError`
    - Create `src/data/live/feed_manager.py` with the `FeedManager` class and `FeedCapacityError` exception
    - `FeedCapacityError`: exception with `con_id`, `symbol`, `current_count` attributes per the design document. Descriptive message referencing CT-04.
    - Define `_FeedSubscription` internal dataclass per the design: `con_id`, `req_id`, `contract`, `ref_count`, `accumulator`, `aggregator`, `rth_sessions`, `timezone_id`, `last_tick_time`, `last_tick_price`, `is_stale`, `is_paused`, `staleness_task`, `consumers`, `bar_windows`, `df_cache`, `df_dirty`
    - Constructor: accept `gateway: Any` (duck-typed), `context: LiveContext`, and keyword-only `consumer_queue_maxsize: int = 1_000`, `feed_queue_maxsize: int = 10_000`, `staleness_multiplier: float = 2.0`, `daily_bar_wait_timeout_sec: float = 120.0`
    - `subscribe(contract, consumer_name, consumer_queue, timeframe, min_warmup_bars)`: request contract details if not cached → parse RTH → create BarAccumulator + TimeframeAggregator if first subscription for this conId → increment ref count → register consumer queue → enforce 100-line cap via `FeedCapacityError` (Req 1.5)
    - `unsubscribe(contract, consumer_name, timeframe)`: remove consumer queue, decrement ref count, if ref count reaches 0 → `cancel_market_data`, evict all state including last-price cache (Req 1.4, 10.4)
    - Import from `src/data/live/bar_accumulator` (`BarAccumulator`), `src/data/live/aggregator` (`TimeframeAggregator`), `src/data/live/gap_fill` (`GapFillCoordinator`), `src/data/historical/normalizer` (`parse_trading_hours`), `src/core/const`, `src/core/errors`
    - Module-level `__all__ = ["FeedCapacityError", "FeedManager"]`
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 8.6, 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 10.4, 10.5, NFR-5_
    - **Files Modified**: `src/data/live/feed_manager.py`
    - **Dependencies**: Tasks 3.1, 3.4, 6.1 must be complete
    - **Testing Criteria**: `ruff check src/data/live/feed_manager.py`
    - **Estimated Complexity**: High

  - [x] 8.2 Implement `FeedManager` — event loop, tick routing, and gateway integration
    - `run()`: register as gateway consumer with name `"feed_manager"` and event types `tick_price`, `tick_size`, `error`, `contract_details`, `contract_details_end`, `reconnection_complete`, `historical_data`, `historical_data_end`, `connection_closed` (Req 8.1). Consume from `self._feed_queue` in a loop. Route events by `type`:
      - `tick_price` (tick_type==4): route to correct BarAccumulator by `req_id`, update last-price cache (Req 10.1)
      - `tick_size` (tick_type==5): route to correct BarAccumulator by `req_id`
      - `error`: classify via `IBKR_ERROR_POLICIES`, execute action per policy (Req 8.8)
      - `contract_details`: cache RTH schedule, resume subscription activation (Req 9.1, 9.2)
      - `contract_details_end`: mark contract details received
      - `reconnection_complete`: compare `resubscribed_count` vs active count (Req 1.8, 1.9), clear paused flag, trigger gap-fill
      - `connection_closed`: pause all, mark all stale, retain subscription records (Req 1.7, 8.7)
      - `historical_data` / `historical_data_end`: forward to GapFillCoordinator
    - `stop()`: deregister from gateway, cancel all staleness tasks, flush all BarAccumulators, clean up
    - Allocate request IDs from `context.request_id_dispenser` (Req 8.4)
    - Call gateway outbound methods directly from asyncio thread (Req 8.5)
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.7, 8.8, 1.7, 1.8, 1.9, 10.1, NFR-1_
    - **Files Modified**: `src/data/live/feed_manager.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `ruff check src/data/live/feed_manager.py`
    - **Estimated Complexity**: High

  - [x] 8.3 Implement `FeedManager` — bar delivery, contiguity assertion, and rolling windows
    - `_on_base_bar_completed(con_id, bar)`: append to rolling window, run contiguity assertion, fan out to base-timeframe consumer queues, forward to TimeframeAggregator (Req 5.1, 5.2, 5.4)
    - `_on_aggregated_bar_completed(con_id, timeframe, bar)`: append to rolling window, run contiguity assertion, fan out to consumer queues for that timeframe (Req 5.1, 5.2)
    - Contiguity assertion: build expected `pd.date_range`, compare against actual timestamps, insert placeholder bars for any missing timestamps (Req 5.2, 5.3)
    - Rolling window: `collections.deque(maxlen=max_warmup + 50)` per (conId, timeframe) (Req 5.5, NFR-2)
    - Queue fan-out: `asyncio.Queue.put_nowait()`, catch `asyncio.QueueFull` → drop bar for that consumer, log WARNING (Req 5.6)
    - `get_bar_window(con_id, timeframe) -> pd.DataFrame`: cache + dirty-flag pattern, rebuild DataFrame only when dirty (Req 5.7)
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, NFR-2, NFR-3, AC-12, AC-13, AC-23_
    - **Files Modified**: `src/data/live/feed_manager.py`
    - **Dependencies**: Task 8.2 must be complete
    - **Testing Criteria**: `ruff check src/data/live/feed_manager.py`
    - **Estimated Complexity**: High

  - [x] 8.4 Implement `FeedManager` — staleness detection, last-price cache, and RTH determination
    - `_staleness_check_loop(con_id)`: periodic check every `base_bar_period_seconds`. If last tick time exceeds `2 × base_bar_period_seconds` during RTH → mark stale, pause consumers, cancel + re-subscribe with new req_id (Req 6.1, 6.2, 6.3). If no recovery in 30s → escalate to reconnection (Req 6.4). No staleness checks outside RTH (Req 6.7). Execute each action independently — if one fails, continue (Req 6.9).
    - `get_last_price(contract_key) -> float | None`: return cached price, or None (Req 10.2)
    - `get_last_price_time(contract_key) -> datetime | None`: return cached timestamp, or None (Req 10.3)
    - During RECONNECTING state: continue returning cached prices (Req 10.6)
    - `_is_within_rth(con_id, utc_now) -> bool`: check against cached RTH sessions (Req 9.4)
    - Contract details timeout: 30s → fall back to US equity RTH 09:30–16:00 US/Eastern → UTC (Req 9.5, 9.6)
    - Daily bar visibility: delay delivery to daily strategy queue until prior day's bar available or 120s timeout (Req 11.4)
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 6.9, 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 10.1, 10.2, 10.3, 10.5, 10.6, 11.1, 11.2, 11.3, 11.4, NFR-6_
    - **Files Modified**: `src/data/live/feed_manager.py`
    - **Dependencies**: Task 8.3 must be complete
    - **Testing Criteria**: `ruff check src/data/live/feed_manager.py`
    - **Estimated Complexity**: High

  - [x] 8.5 Write unit tests for FeedManager — subscription lifecycle and reference counting
    - Create `tests/unit/data/live/test_feed_manager.py`
    - Test subscribe first consumer: `reqMktData` called once on gateway, ref count = 1
    - Test subscribe second consumer same contract: NO second `reqMktData`, ref count = 2, both queues in fan-out
    - Test unsubscribe one consumer: ref count decrements, remaining consumer still receives bars
    - Test unsubscribe last consumer: `cancelMktData` called, all state evicted
    - Test 100-feed cap: subscribe 100 distinct contracts succeeds, 101st raises `FeedCapacityError`
    - Test `FeedCapacityError` attributes: `con_id`, `symbol`, `current_count` correctly set
    - Test reconnection_complete: paused flag cleared, gap-fill triggered, subscription count mismatch → CRITICAL log (Req 1.9)
    - Test connection_closed: all feeds marked stale, paused flag set, subscription records retained (Req 1.7, 8.7)
    - Test contract details caching: second subscribe for same contract does NOT re-request details
    - All tests use `MockGateway` per the design's Test Boundary Design
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.7, 1.8, 1.9, 8.7, AC-3, AC-4, AC-5_
    - **Files Modified**: `tests/unit/data/live/test_feed_manager.py`
    - **Dependencies**: Task 8.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_feed_manager.py -v -k "subscription or reference or capacity or reconnect or connection_closed"`
    - **Estimated Complexity**: High

  - [x] 8.6 Write unit tests for FeedManager — bar delivery, contiguity, and rolling windows
    - Test completed base bar appended to rolling window and delivered to consumer queue
    - Test aggregated bar delivered to correct timeframe consumer queue only
    - Test contiguity assertion passes with sequential timestamps
    - Test contiguity failure: missing bar → placeholder inserted with prev close, volume=0, synthetic=True
    - Test contiguity failure with no preceding bar → placeholder skipped, WARNING logged
    - Test rolling window depth: after `max_warmup + 50 + 1` bars, window length = `max_warmup + 50`, oldest bar evicted
    - Test consumer queue full: bar dropped for that consumer, WARNING logged, other consumers unaffected (Req 5.6)
    - Test `get_bar_window()` returns DataFrame with UTC DatetimeIndex and OHLCV + synthetic columns
    - Test `get_bar_window()` caching: DataFrame rebuilt only when dirty flag set
    - Test multiple consumers same contract different timeframes: base consumer gets base bars, 15-min consumer gets 15-min bars
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, NFR-2, AC-12, AC-13, AC-23, EC-15, EC-17_
    - **Files Modified**: `tests/unit/data/live/test_feed_manager.py`
    - **Dependencies**: Task 8.5 must be complete (or co-developed)
    - **Testing Criteria**: `pytest tests/unit/data/live/test_feed_manager.py -v -k "bar_delivery or contiguity or rolling_window or queue_full or get_bar_window"`
    - **Estimated Complexity**: High

  - [x] 8.7 Write unit tests for FeedManager — staleness, last-price cache, RTH, and daily bar
    - Test staleness detection: no tick for 2× base interval during RTH → feed marked stale (Req 6.1)
    - Test staleness check frequency: fires every base_bar_period_seconds (Req 6.2)
    - Test staleness response: log WARNING, mark stale, stop delivery, cancel + re-subscribe with new req_id (Req 6.3)
    - Test staleness recovery timeout: no tick within 30s → escalate to reconnection (Req 6.4)
    - Test no staleness outside RTH: zero ticks outside RTH → no staleness detected (Req 6.7, EC-11)
    - Test `get_last_price()` returns latest LAST tick price (Req 10.1, 10.2)
    - Test `get_last_price()` returns None for unsubscribed contract (Req 10.2)
    - Test `get_last_price_time()` returns UTC timestamp of latest tick (Req 10.3)
    - Test last-price eviction: after unsubscribe (ref=0), both `get_last_price` and `get_last_price_time` return None atomically (Req 10.4, 10.5, AC-26, AC-27)
    - Test during RECONNECTING: cached prices still returned (Req 10.6)
    - Test `_is_within_rth()` with cached sessions
    - Test contract details timeout: 30s → fall back to US equity RTH defaults (Req 9.5)
    - Test malformed `tradingHours` → fall back to US equity RTH defaults (Req 9.6)
    - Test daily bar not visible during session (Req 11.1, AC-16)
    - Test daily bar emitted only after RTH session close (Req 11.2)
    - Test daily bar delay: empty daily window at wake → delay up to 120s before skipping (Req 11.4, AC-28)
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.7, 9.4, 9.5, 9.6, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 11.1, 11.2, 11.4, AC-9, AC-14, AC-15, AC-16, AC-26, AC-27, AC-28, EC-11, EC-18_
    - **Files Modified**: `tests/unit/data/live/test_feed_manager.py`
    - **Dependencies**: Task 8.5 must be complete (or co-developed)
    - **Testing Criteria**: `pytest tests/unit/data/live/test_feed_manager.py -v -k "staleness or last_price or rth or daily"`
    - **Estimated Complexity**: High

  - [x]* 8.8 Write property tests for FeedManager (Properties 8, 9, 10, 11, 12, 13, 14, 15, 20)
    - **Property 8: Reference Count Consistency** — for any sequence of subscribe/unsubscribe operations, `reqMktData` calls = distinct conIds subscribed at least once, `cancelMktData` calls = distinct conIds with ref count dropped to zero.
    - **Property 9: Contiguity of Rolling Bar Window** — for any non-empty rolling bar window, timestamps form a contiguous sequence with no gaps.
    - **Property 10: Rolling Window Eviction at Depth Limit** — after D+1 bars appended to a window with depth D, exactly D bars remain, oldest evicted.
    - **Property 11: Bar Window Round-Trip** — for any bar appended, `get_bar_window()` returns a DataFrame containing that bar at the correct timestamp.
    - **Property 12: Last-Price Tracks Most Recent Tick** — after N tick events, `get_last_price()` returns the price from the most recent tick.
    - **Property 13: Last-Price Eviction on Full Unsubscribe** — after all consumers unsubscribe, both `get_last_price()` and `get_last_price_time()` return None.
    - **Property 14: Staleness Detection Within RTH** — if no tick received for 2× base_bar_period during RTH, feed is marked stale.
    - **Property 15: No Staleness Detection Outside RTH** — zero ticks for any duration outside RTH does not trigger staleness.
    - **Property 20: Consumer Queue Isolation on Overflow** — when one queue is full, bar delivery succeeds for remaining consumers.
    - Tag each test: `# Feature: live-market-data-feed-bar-aggregator, Property N: Title`
    - Use Hypothesis strategies: `subscription_operations` generating subscribe/unsubscribe sequences, `tick_sequence` for price tracking
    - Minimum 100 examples, `deadline=None`
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 5.2, 5.5, 5.6, 5.7, 6.1, 6.2, 6.7, 10.1, 10.2, 10.4, AC-3, AC-4, AC-9, AC-12, AC-13, AC-15, AC-23, AC-26, AC-27_
    - **Files Modified**: `tests/unit/data/live/test_feed_manager_properties.py`
    - **Dependencies**: Task 8.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/live/test_feed_manager_properties.py -v`
    - **Estimated Complexity**: High

- [x] 9. Verify Layer 3
  - Ensure all checks pass: `ruff check src/data/live/feed_manager.py` (zero violations), `pytest tests/unit/data/live/ -v` (100% pass rate), and `lint-imports` (zero violations — confirm `src.data.live` does not import `src.gateway`).

- [x] 10. Checkpoint — All production modules complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/ -x --tb=short`

- [x] 11. Layer 4 — Integration tests, package exports, and final verification
  - [x] 11.1 Finalize `src/data/live/__init__.py` exports
    - Update `src/data/live/__init__.py` with final imports and alphabetically sorted `__all__`:
      - Import `TimeframeAggregator` from `src.data.live.aggregator`
      - Import `BarAccumulator` from `src.data.live.bar_accumulator`
      - Import `FeedCapacityError`, `FeedManager` from `src.data.live.feed_manager`
      - Import `GapFillCoordinator`, `GapFillRequest`, `GapFillResult` from `src.data.live.gap_fill`
    - `__all__` = `["BarAccumulator", "FeedCapacityError", "FeedManager", "GapFillCoordinator", "GapFillRequest", "GapFillResult", "TimeframeAggregator"]`
    - _Requirements: NFR-5_
    - **Files Modified**: `src/data/live/__init__.py`
    - **Dependencies**: Tasks 3.1, 3.4, 6.1, 8.4 must be complete
    - **Testing Criteria**: `python -c "from src.data.live import FeedManager, BarAccumulator, TimeframeAggregator, GapFillCoordinator, GapFillRequest, GapFillResult, FeedCapacityError; print('OK')"`
    - **Estimated Complexity**: Low

  - [x] 11.2 Write mocked-gateway integration test — full tick-to-aggregated-bar flow
    - Create `tests/integration/data/live/test_feed_integration.py`
    - Test full flow: MockGateway → subscribe contract → push tick_price + tick_size events → timer fires → base bar delivered to consumer queue → aggregator accumulates → after N base bars → aggregated bar delivered → verify OHLCV via `math.isclose`
    - Test with 5-min base, 15-min target: push 3 sets of ticks → 3 base bars emitted → 1 aggregated 15-min bar emitted with correct fold
    - Use `MockGateway` with `contract_details` event providing realistic `tradingHours` string
    - Verify end-to-end bar dict format matches canonical schema
    - _Requirements: 2.1, 3.1, 4.1, 5.1, 8.1, AC-1, AC-6, AC-7_
    - **Files Modified**: `tests/integration/data/live/test_feed_integration.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/data/live/test_feed_integration.py -v -k "tick_to_aggregated"`
    - **Estimated Complexity**: High

  - [x] 11.3 Write mocked-gateway integration test — reconnection → gap-fill → re-aggregate → resume
    - Test reconnection flow: subscribe → receive bars → push `connection_closed` → all feeds paused → push `reconnection_complete` → gap-fill triggered → `historical_data` bars pushed → stitched → re-aggregated → cross-TF verified → strategies resumed
    - Verify deduplication: cached bars preserved over recovered bars with same timestamp
    - Verify re-aggregation: higher-TF bars regenerated from recovered + cached base bars
    - Verify gap-fill pacing: 11s sleep between chunks
    - _Requirements: 1.7, 1.8, 7.1, 7.3, 7.6, 7.7, 7.8, AC-10, AC-11_
    - **Files Modified**: `tests/integration/data/live/test_feed_integration.py`
    - **Dependencies**: Task 11.2 must be complete (or co-developed)
    - **Testing Criteria**: `pytest tests/integration/data/live/test_feed_integration.py -v -k "reconnection_gap_fill"`
    - **Estimated Complexity**: High

  - [x] 11.4 Write mocked-gateway integration test — staleness → cancel → re-subscribe → recovery
    - Test staleness flow: subscribe → stop pushing ticks → staleness timer fires (mocked time) → feed marked stale → `cancelMktData` called → re-subscribe with new req_id → push new ticks → recovery
    - Verify no bars delivered while stale
    - Verify 30s escalation timeout when re-subscribe fails to produce ticks
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, AC-9_
    - **Files Modified**: `tests/integration/data/live/test_feed_integration.py`
    - **Dependencies**: Task 11.2 must be complete (or co-developed)
    - **Testing Criteria**: `pytest tests/integration/data/live/test_feed_integration.py -v -k "staleness_recovery"`
    - **Estimated Complexity**: Medium

  - [x] 11.5 Write mocked-gateway integration test — multi-consumer and 100-feed cap
    - Test multi-consumer same contract different timeframes: one base feed, one accumulator, base bars + 15-min aggregated bars delivered to correct consumer queues
    - Test 100-feed cap enforcement: 100 subscriptions succeed, 101st raises `FeedCapacityError`
    - Test daily bar visibility: yesterday's bar visible, today's in-progress NOT visible
    - _Requirements: 1.5, 5.4, 11.1, 11.2, AC-5, AC-16, EC-5, EC-17, EC-18_
    - **Files Modified**: `tests/integration/data/live/test_feed_integration.py`
    - **Dependencies**: Task 11.2 must be complete (or co-developed)
    - **Testing Criteria**: `pytest tests/integration/data/live/test_feed_integration.py -v -k "multi_consumer or feed_cap or daily_visibility"`
    - **Estimated Complexity**: Medium

  - [x] 11.6 Create deferred live-connection test stubs (`@pytest.mark.requires_tws`)
    - Create `tests/integration/data/live/test_feed_live.py` with stub tests marked `@pytest.mark.requires_tws`
    - Stub: Real tick stream → bar construction → compare with TWS 5-min bars
    - Stub: Real reconnection (TWS restart) → gap-fill → bar continuity
    - Stub: Real contract details → RTH parsing → placeholder timing
    - Each stub has descriptive docstring and `pytest.skip("Live TWS connection required")` body
    - _Requirements: NFR-5_
    - **Files Modified**: `tests/integration/data/live/test_feed_live.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/data/live/test_feed_live.py --co -q` (collected but not run)
    - **Estimated Complexity**: Low

- [x] 12. Final verification gate
  - Run full test suite: `pytest tests/ -x --tb=short` (zero failures)
  - Run ruff: `ruff check src/data/live/` (zero violations)
  - Run import-linter: `lint-imports` (zero violations)
  - Run coverage on Feature 4.3 modules: `pytest tests/unit/data/live/ tests/integration/data/live/ --cov=src/data/live --cov-report=term-missing --cov-fail-under=100` (100% line coverage on production modules)
  - Verify `src/data/live/` does not import from `src/gateway/` or `src/execution/`: confirmed by `lint-imports` pass

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document (23 total, all covered)
- Unit tests validate specific examples and edge cases
- All classes accept the gateway via constructor injection (duck-typed `Any`) — no imports from `src/gateway/` in `src/data/live/`
- `MockGateway` pattern from design.md `Test Boundary Design` section used for all tests
- All bar timestamps are UTC-aware. All bar periods are configurable via `BAR_PERIOD_SECONDS[config.data.base_bar_interval]`

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.4"] },
    { "id": 1, "tasks": ["1.3", "1.5"] },
    { "id": 2, "tasks": ["3.1", "3.4"] },
    { "id": 3, "tasks": ["3.2", "3.3", "3.5", "3.6", "6.1"] },
    { "id": 4, "tasks": ["6.2", "6.3"] },
    { "id": 5, "tasks": ["8.1"] },
    { "id": 6, "tasks": ["8.2"] },
    { "id": 7, "tasks": ["8.3"] },
    { "id": 8, "tasks": ["8.4"] },
    { "id": 9, "tasks": ["8.5", "8.6", "8.7", "8.8"] },
    { "id": 10, "tasks": ["11.1"] },
    { "id": 11, "tasks": ["11.2", "11.6"] },
    { "id": 12, "tasks": ["11.3", "11.4", "11.5"] }
  ]
}
```
