# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `data_pipeline.md` | PRIMARY | §7 Live cache tick-to-bar construction, §9 MTF atomic baseline + OHLCV fold, §10 Bar completeness + placeholder generation, §11 Cross-timeframe verification, §12 Lookahead prevention, §13 Staleness guard, §14 Disconnect recovery gap-fill, §15 Daily strategy scheduling, §16 reqHistoricalData reference |
| `tech_constraints.md` | PRIMARY | §2 ibapi thread bridge (janus inbound, direct outbound), §2 asyncio.Queue per-consumer fan-out, §2 multi-strategy concurrency with TaskGroup, §2 rate limiting, §9 Prohibition table (no shared mutable state between strategies, no blocking event loop) |
| `execution_live.md` | SECONDARY | §4 Signal freshness windows (timeframe-proportional), §4 No-fly zones, §4 Price cap guard (needs last price), §4 Daily strategy scheduling (15:50 ET wake) |
| `contracts.md` | SECONDARY | §3 DataFrame-to-array boundary (DataFrameAdapter.extract), §5 Pydantic validation at trust boundaries, §11 Computation time budgets (timeframe-proportional), §12 Boot reconciliation (not this feature, but gap-fill relates), §13 Strategy lifecycle (paused = data yes, signals no) |
| `architecture.md` | SECONDARY | §2 Project layout (`src/data/live/`), §3 Module responsibilities, §4 Cross-contamination prevention (`src/data/` cannot import `src/gateway/` directly — gateway passed via DI), §9 `__all__` exports |
| `product_requirements.md` | SECONDARY | CT-04 (100 concurrent market data lines), CT-05 (feed deduplication via reference counting), GW-06 (runtime consumer registration/deregistration), DI-07 (gap detection and logging) |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution in This Feature |
|---|---|---|---|
| #1 | `on_bar()` / `on_tick()` engine dispatch hooks | Adjacent — 4.3 produces bar events that 5.1 consumes | 4.3 defines the bar event dict format and per-strategy queue delivery mechanism. The dispatch hook signatures are deferred to Feature 5.1. 4.3 only delivers completed bars to asyncio.Queue; it does not invoke `generate_signals()`. |
| #5 | `synthetic` flag storage and access pattern | Directly relevant — placeholder bars carry this flag | Resolved per Track C audit: `synthetic` stored as a boolean column in both the live cache DataFrame and Parquet. `DataFrameAdapter.extract()` ignores it (picks OHLCV columns by name). Placeholder bars set `synthetic=True`. |
| #8 | Reconnection gap-fill ordering | Directly relevant — 4.3 implements gap-fill | Resolved: All-at-once blocking resume. ALL symbols must complete gap-fill before ANY strategy resumes. Priority ordering: alphabetical by symbol (deterministic, simple). If gap exceeds max `reqHistoricalData` duration for the base interval, chunk the request using the same chunking logic from `data_pipeline.md` §3 (walk backwards in compliant windows). |
| #13 | Lock in ID dispensers — threading clarification | Relevant — `RequestIdDispenser` used for market data request IDs | Already resolved. `RequestIdDispenser` uses `threading.Lock` for atomic counter protection. Acceptable per pre-decided resolution. 4.3 calls `request_id_dispenser.next()` from the asyncio thread only (no cross-thread concern for this feature). |
| #14 | Dual timing mechanism | Not directly relevant — 4.3 uses wall-clock asyncio timers for bar closure, not perf_counter for budget measurement | No action needed. Bar closure timers use `asyncio` scheduled callbacks aligned to bar boundaries. Computation budget enforcement is Feature 5.1's concern. |
| #15 | DI application context (LiveContext) | Relevant — all Phase 4 classes receive LiveContext | Resolved in Feature 4.1. `LiveContext` frozen dataclass is the dependency container. 4.3 classes receive `LiveContext` via constructor injection, extracting `config`, `request_id_dispenser`, and `janus_queue` from it. The gateway instance is passed as a separate constructor parameter (not in LiveContext, per architecture — `src/data/` does not import `src/gateway/`). |
| #20 | Universe/factor strategy support | Guard rail — feed subscription must be opt-in | 4.3's `FeedManager` supports opt-in subscription. Universe strategies (Phase 8) do not subscribe to live feeds — they read from ParquetStore. Feed subscription is per-contract, requested explicitly. No mandatory "subscribe everything" pattern. |
| #28 | CLI module extraction (research.py → src/cli/) | Not directly relevant | Already completed in Feature 4.1 as a pre-task. `live.py` and `src/cli/` exist. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md

- **Track C audit (2026-09-03)**: `src/live/` split into `src/gateway/` + `src/execution/`. Live data modules go in `src/data/live/` per `architecture.md` §3. Feature 4.3 creates `src/data/live/` package.
- **Track C audit (2026-09-03)**: `IBKR_ERROR_POLICIES` in `src/core/errors.py` already classifies market data error codes 162, 321, 354, 366, 2104, 2106, 2158. Feature 4.3 consumes these classifications for error handling in gap-fill and subscription management.
- **Feature 4.1 review (2026-09-05)**: `contractDetails()` callback now extracts structured `tradingHours`, `liquidHours`, and `timeZoneId` fields into a dict. Feature 4.3 consumes these for RTH boundary determination.
- **Feature 4.1 review (2026-09-05)**: Heartbeat and reconnection loops are wired. The gateway pushes `reconnection_complete` events to janus. Feature 4.3 listens for these to trigger gap-fill.

### review_backlog.md

- **Feature 4.1 T3 — `_enqueue_kill_signal()` using `asyncio.get_event_loop()`**: Not relevant to 4.3 scope. Deferred to Feature 5.4.
- **Feature 4.1 T3 — `import-linter` stale `src.live` contracts**: Verified resolved in Feature 4.1 review. No action needed.
- No open T2 items directly applicable to Feature 4.3 scope.

---

## Introduction

Feature 4.3 provides the live market data infrastructure that bridges the TWS Gateway (Feature 4.1) to strategy execution (Feature 5.1). It converts streaming tick data from IBKR into completed OHLCV bars at configurable timeframes, enforces bar completeness via wall-clock timers, generates zero-volume placeholder bars during quiet periods, aggregates base bars into higher timeframes with cross-timeframe integrity verification, detects data staleness, manages feed subscriptions with reference-counted deduplication, and coordinates historical gap-fill after reconnections.

This feature produces standalone, testable components. Wiring into `live.py`'s main loop and strategy dispatch is deferred to Feature 5.1.

## Glossary

- **BarAccumulator**: Class that builds OHLCV bars from streaming tick data for a single contract at the base bar interval.
- **TimeframeAggregator**: Class that folds completed base bars into higher-timeframe bars (15m, 1h, 4h, 1 day) using deterministic OHLCV aggregation rules.
- **FeedManager**: Class that manages market data subscriptions, reference-counted deduplication, tick routing, and feed lifecycle.
- **GapFillCoordinator**: Class that orchestrates historical data requests after reconnection to fill gaps in the live bar cache.
- **Base_Bar_Interval**: The configurable lowest-resolution bar built from ticks, read from `config.yaml → data.base_bar_interval` (default: `"5 mins"`).
- **RTH**: Regular Trading Hours — the exchange's standard session hours as reported by IBKR `ContractDetails.tradingHours`.
- **Synthetic_Bar**: A placeholder bar generated when zero ticks are received during a complete bar period. OHLC set to previous bar's close, volume 0.0, `synthetic=True`.
- **Staleness**: Condition where no tick has been received for 2× the base bar interval during RTH.
- **OHLCV_Fold**: Deterministic aggregation of N base bars into one higher-timeframe bar: open=first open, high=max(highs), low=min(lows), close=last close, volume=sum(volumes).
- **Contiguity_Assertion**: Verification that a bar DataFrame has no timestamp gaps — `expected_timestamps.difference(actual_timestamps)` is empty.

---

## Requirements

### Requirement 1: Feed Subscription Lifecycle

**User Story:** As a live trading operator, I want the system to manage market data feed subscriptions with reference-counted deduplication, so that multiple strategies sharing the same contract do not waste IBKR market data line slots.

#### Acceptance Criteria

1. THE FeedManager SHALL maintain a reference count per active market data subscription, keyed by the IBKR `conId` integer obtained from the `contract_details` event for each subscribed contract.
2. WHEN a subscription is requested for a contract whose `conId` already has an active feed, THE FeedManager SHALL increment the reference count for that `conId` and add the requesting consumer's `asyncio.Queue` to the tick fan-out list for that subscription without issuing a duplicate `reqMktData` call.
3. WHEN a consumer releases its subscription and the reference count for that `conId` decreases but remains above zero, THE FeedManager SHALL remove only that consumer's `asyncio.Queue` from the tick fan-out list while keeping the underlying feed and all remaining consumers active.
4. WHEN a consumer releases its subscription and the reference count for that `conId` reaches zero, THE FeedManager SHALL call `cancelMktData` on the gateway to free the market data line.
5. IF a subscription is requested and the total number of active unique subscriptions (distinct `conId` values with reference count >= 1) is equal to or exceeds 100, THEN THE FeedManager SHALL raise a `FeedCapacityError` indicating the CT-04 market data line budget is exhausted and identifying the rejected contract.
6. THE FeedManager SHALL call `reqMktData` with the exact pattern: `client.reqMktData(req_id, contract, "", False, False, [])` per `data_pipeline.md` §7 — empty `genericTickList`, `snapshot=False`, `regulatorySnapshot=False`.
7. WHEN the gateway transitions to RECONNECTING state, THE FeedManager SHALL set an internal paused flag, discard any tick events received while paused, halt bar accumulation on all BarAccumulators, and retain all subscription records (keyed by `conId` with their reference counts and consumer lists) for restoration after reconnection.
8. WHEN a `reconnection_complete` event is received, THE FeedManager SHALL compare the `resubscribed_count` field from the event against the number of active subscriptions tracked by the FeedManager, clear the paused flag, and trigger gap-fill via the GapFillCoordinator.
9. IF the `resubscribed_count` in the `reconnection_complete` event does not equal the FeedManager's tracked active subscription count, THEN THE FeedManager SHALL log a CRITICAL message with domain tag `[SYSTEM.DATA]` identifying the mismatch (expected vs actual counts) and pause all strategies pending operator review.

---

### Requirement 2: Tick-to-Bar Construction

**User Story:** As a live trading system, I want streaming tick data converted into completed OHLCV bars at the configured base interval, so that strategies receive clean, closed-bar data for signal generation.

#### Acceptance Criteria

1. THE BarAccumulator SHALL build OHLCV bars exclusively from `tickPrice` events with tick type LAST (4) and `tickSize` events with tick type LAST_SIZE (5) per `data_pipeline.md` §7.
2. THE BarAccumulator SHALL use the base bar interval from `config.yaml → data.base_bar_interval` and read bar period seconds from `BAR_PERIOD_SECONDS` in `src/core/const.py`. The BarAccumulator SHALL NOT hardcode `300` or `"5 mins"` as a structural constant.
3. THE BarAccumulator SHALL support bar periods as low as 60 seconds per `data_pipeline.md` §10.
4. WHEN a `tickPrice` event with tick type LAST (4) is received, THE BarAccumulator SHALL update the in-progress bar's open (if this is the first price tick in the current bar period), high (max of current high and tick price), low (min of current low and tick price), and close (tick price). WHEN a `tickSize` event with tick type LAST_SIZE (5) is received, THE BarAccumulator SHALL add the tick size to the in-progress bar's accumulated volume.
5. WHEN the first `tickPrice` LAST event of a new bar period arrives, THE BarAccumulator SHALL set the open price to that tick's price.
6. THE BarAccumulator SHALL close bars using a wall-clock timer aligned to clock-rounded bar period boundaries (bar periods divide evenly from midnight UTC for intraday intervals, e.g., 5-min bars fire at :00, :05, :10, …, and 1-hour bars fire at the top of each hour), NOT reliant on incoming ticks alone, per `data_pipeline.md` §10.
7. WHEN the wall-clock timer fires and at least one `tickPrice` LAST event was received during the bar period, THE BarAccumulator SHALL emit a completed bar event with `synthetic=False`.
8. WHEN the wall-clock timer fires and zero `tickPrice` LAST events were received during the bar period (regardless of whether `tickSize` events were received), THE BarAccumulator SHALL generate a synthetic placeholder bar with OHLC equal to the previous bar's close, volume equal to 0.0, and `synthetic=True` per `data_pipeline.md` §10. Volume from any `tickSize` events received during that period is discarded since no valid price context exists.
9. IF no previous bar exists when a placeholder is needed (first bar after startup), THEN THE BarAccumulator SHALL skip placeholder generation and log a WARNING with domain tag `[SYSTEM.DATA]`.
10. THE BarAccumulator SHALL NOT generate placeholder bars outside RTH unless `allow_outside_rth` is configured as `true` per `data_pipeline.md` §10.
11. THE BarAccumulator SHALL assign the bar timestamp to the bar period's open time (the start of the period boundary, not the close) and normalize all bar timestamps to UTC per `data_pipeline.md` §5 and the OHLCV fold timestamp rule in `data_pipeline.md` §9.
12. THE BarAccumulator SHALL be accessed only from the asyncio thread — no thread-safety locking is required per `tech_constraints.md` §2.
13. WHEN a session close event or strategy deactivation occurs, THE BarAccumulator SHALL flush the current in-progress partial bar as a completed bar (with `synthetic=False` if at least one `tickPrice` LAST event was received, or skip emission if zero `tickPrice` LAST events were received) per `data_pipeline.md` §7.
14. THE BarAccumulator SHALL log all synthetic bar generation at DEBUG level with domain tag `[SYSTEM.DATA]` including the symbol and bar timestamp per `data_pipeline.md` §10.

---

### Requirement 3: Multi-Timeframe Aggregation

**User Story:** As a live trading system running strategies at multiple timeframes, I want base bars automatically aggregated into higher timeframes (15m, 1h, 4h, 1 day) using deterministic OHLCV fold rules, so that each strategy receives bars at its configured resolution.

#### Acceptance Criteria

1. THE TimeframeAggregator SHALL aggregate base bars into higher timeframes listed in `config.yaml → data.aggregation_targets` using the deterministic OHLCV fold rules from `data_pipeline.md` §9: open=first open, high=max(highs), low=min(lows), close=last close, volume=sum(volumes).
2. THE TimeframeAggregator SHALL compute the number of constituent base bars required per target timeframe using two formulas: for intraday targets, `BAR_PERIOD_SECONDS[target] // BAR_PERIOD_SECONDS[base]`; for the `"1 day"` target, `RTH_MINUTES_PER_DAY // BAR_SIZE_MINUTES[base]` (e.g., for a 5-min base: 15m needs `900 // 300 = 3`, 1h needs `3600 // 300 = 12`, 4h needs `14400 // 300 = 48`, 1 day RTH needs `390 // 5 = 78`). IF an aggregation target in `config.yaml → data.aggregation_targets` is not present in `VALID_BAR_SIZES`, or the target's period in seconds is not an exact integer multiple of the base bar interval's period in seconds (for intraday targets), or `RTH_MINUTES_PER_DAY` is not an exact integer multiple of the base bar's duration in minutes (for the `"1 day"` target), THEN THE TimeframeAggregator SHALL raise a configuration error at initialization time before processing any bars.
3. THE TimeframeAggregator SHALL NOT emit a higher-timeframe bar until the FINAL constituent base bar has closed per `data_pipeline.md` §9.
4. WHEN the final constituent base bar for a higher timeframe closes, THE TimeframeAggregator SHALL emit the aggregated bar immediately and reset the aggregation buffer.
5. THE TimeframeAggregator SHALL maintain one aggregation buffer per (contract, target_timeframe) pair.
6. THE TimeframeAggregator SHALL assign the aggregated bar's timestamp to the first constituent bar's timestamp per `data_pipeline.md` §9.
7. WHEN an aggregation target in `config.yaml → data.aggregation_targets` equals the base bar interval from `config.yaml → data.base_bar_interval`, THE TimeframeAggregator SHALL skip aggregation for that target and pass completed base bars through directly to consumers without buffering.
8. WHEN all constituent base bars within an aggregated bar have `synthetic=True`, THE TimeframeAggregator SHALL set the aggregated bar's `synthetic` flag to `True`. WHEN at least one constituent base bar has `synthetic=False`, THE TimeframeAggregator SHALL set the aggregated bar's `synthetic` flag to `False`.
9. IF a base bar arrives out of timestamp order relative to the current aggregation buffer contents, THEN THE TimeframeAggregator SHALL log a WARNING with domain tag `[SYSTEM.DATA]` including the contract, target timeframe, expected timestamp, and received timestamp, and discard the out-of-order bar without corrupting the buffer.
10. IF a base bar has invalid OHLCV values (negative prices, NaN, Inf, or high < low), THEN THE TimeframeAggregator SHALL log a WARNING with domain tag `[SYSTEM.DATA]` including the contract, target timeframe, and the specific invalid values, and discard the bar without corrupting the aggregation buffer. IF the discarded bar was the final constituent bar for the current aggregation period, THEN the aggregated bar emission SHALL be delayed until a replacement valid bar arrives.

---

### Requirement 4: Cross-Timeframe Alignment Verification

**User Story:** As a system operator, I want every aggregated higher-timeframe bar verified against its constituent base bars, so that data corruption is detected immediately and never silently delivered to strategies.

#### Acceptance Criteria

1. THE TimeframeAggregator SHALL verify every emitted higher-timeframe bar against the deterministic OHLCV fold of its retained constituent base bars using `math.isclose(rel_tol=1e-10)` per `data_pipeline.md` §11.
2. THE TimeframeAggregator SHALL verify all five fields: open matches first constituent bar's open, high matches max of all constituent highs, low matches min of all constituent lows, close matches last constituent bar's close, volume matches sum of all constituent volumes.
3. IF cross-timeframe verification fails for any field, THEN THE TimeframeAggregator SHALL log a CRITICAL message with domain tag `[SYSTEM.DATA]` including the contract identifier, target timeframe, the name of each failing field with its expected and actual values, discard the corrupted bar, and attempt re-aggregation by re-applying the deterministic OHLCV fold to the same retained constituent bars per `data_pipeline.md` §11.
4. IF re-aggregation also fails verification, THEN THE TimeframeAggregator SHALL log a second CRITICAL message including the contract identifier, target timeframe, and the text "re-aggregation failed", discard the retained constituent bars for that aggregation period, and pause strategies subscribed to that instrument's affected timeframe.
5. THE TimeframeAggregator SHALL retain constituent base bars in memory until the aggregated bar passes verification per `data_pipeline.md` §11. Constituent bars are released only after successful verification.

---

### Requirement 5: Bar Completeness & Delivery

**User Story:** As a strategy developer, I want to receive only completely closed bars with a contiguous timestamp index, so that my signal logic never operates on partial or gap-ridden data.

#### Acceptance Criteria

1. THE FeedManager SHALL deliver only completed (fully closed) bars to consumer queues. Partial or in-progress bars SHALL NOT be accessible to any consumer per `data_pipeline.md` §10 and §12.
2. WHEN a completed bar is emitted (base or aggregated), THE FeedManager SHALL perform a contiguity assertion on the rolling bar window for that (contract, timeframe) pair: `expected_timestamps.difference(actual_timestamps)` must be empty, where the expected range uses the bar period matching the timeframe of the emitted bar, per `data_pipeline.md` §10.
3. IF the contiguity assertion fails, THEN THE FeedManager SHALL log an ERROR with domain tag `[SYSTEM.DATA]` listing the missing timestamps, and insert placeholder bars for each missing timestamp using OHLC equal to the preceding bar's close, volume equal to 0.0, and `synthetic=True`. IF no preceding bar exists in the window for a given missing timestamp, THEN THE FeedManager SHALL skip that placeholder and log a WARNING.
4. THE FeedManager SHALL fan out completed bars to per-strategy `asyncio.Queue` instances. Each strategy gets its own queue (no shared mutable state between strategies) per `tech_constraints.md` §2.
5. THE FeedManager SHALL maintain a rolling window of completed bars per (contract, timeframe) pair with depth equal to the maximum `min_warmup_bars + 50` across all strategies currently subscribed to that (contract, timeframe) pair per `data_pipeline.md` §7. Older bars beyond that depth are evicted as new bars are appended.
6. WHEN a consumer's `asyncio.Queue` is full (bounded at 1000 items), THE FeedManager SHALL drop the bar event for that consumer regardless of whether the WARNING log call succeeds, prioritizing system stability over complete observability. THE FeedManager SHALL attempt to log a WARNING with the consumer name, current queue size, and the bar's contract and timeframe. Other consumers are unaffected.
7. THE FeedManager SHALL provide a method to retrieve the current rolling bar window as a `pd.DataFrame` with UTC DatetimeIndex and the canonical OHLCV + optional `synthetic` column schema per `data_pipeline.md` §5.

---

### Requirement 6: Staleness Guard

**User Story:** As a system operator, I want the system to detect when a market data feed goes silent during trading hours, so that strategies are paused before generating signals on stale data.

#### Acceptance Criteria

1. THE FeedManager SHALL declare a feed STALE if no tick is received for 2× the base bar interval during RTH per `data_pipeline.md` §13.
2. THE FeedManager SHALL perform staleness checks at intervals equal to the base bar period per `data_pipeline.md` §13.
3. WHEN staleness is detected on a feed, THE FeedManager SHALL log a WARNING with domain tag `[SYSTEM.DATA]` including the contract identifier and the duration since the last received tick, mark the feed as stale, stop delivering bars from that feed to consumer queues, pause strategies subscribed to that instrument, cancel the feed subscription, and re-subscribe using a newly allocated request ID per `data_pipeline.md` §13.
4. IF the re-subscribed feed does not receive a tick within 30 seconds of the re-subscription call, THEN THE FeedManager SHALL escalate to the gateway's reconnection protocol per `data_pipeline.md` §13.
5. WHILE a feed is marked stale, THE FeedManager SHALL NOT deliver any bar events from that feed to consumer queues, ensuring no strategy can generate signals on stale data per `data_pipeline.md` §13.
6. THE FeedManager SHALL determine RTH boundaries from the `tradingHours` and `timeZoneId` fields in the `contract_details` event received from the gateway.
7. THE FeedManager SHALL NOT perform staleness checks outside RTH per `data_pipeline.md` §13. Zero ticks outside RTH are expected and SHALL NOT trigger staleness detection.
8. THE FeedManager SHALL only trigger staleness response actions (pause, cancel, re-subscribe) after confirmed staleness detection via the periodic check. IF the staleness check mechanism itself fails (e.g., timer not firing), THEN THE FeedManager SHALL log an ERROR with domain tag `[SYSTEM.DATA]` but SHALL NOT pre-emptively pause strategies.
9. WHEN staleness is detected, THE FeedManager SHALL execute each response action (log, mark stale, stop delivery, pause strategies, cancel, re-subscribe) independently. IF any individual action fails, THEN THE FeedManager SHALL log the failure at ERROR level with domain tag `[SYSTEM.DATA]` and continue with remaining actions.

---

### Requirement 7: Gap-Fill After Reconnection

**User Story:** As a live trading operator, I want the system to automatically fill data gaps after a disconnection, so that strategies resume with complete bar history and no missing data.

#### Acceptance Criteria

1. WHEN a `reconnection_complete` event is received, THE GapFillCoordinator SHALL identify the gap period per contract as the time between the last completed bar's close timestamp (from the BarAccumulator's rolling window) and the UTC wall-clock time at event receipt.
2. WHEN the gap period for a contract is identified, THE GapFillCoordinator SHALL request historical data to fill the gap via the gateway's `request_historical_data` method, using the base bar interval configured in `config.yaml → data.base_bar_interval`.
3. THE GapFillCoordinator SHALL enforce an 11-second minimum delay between successive `reqHistoricalData` calls using `await asyncio.sleep(11)` per `data_pipeline.md` §1.
4. THE GapFillCoordinator SHALL enforce a maximum of 6 concurrent `reqHistoricalData` requests using an `asyncio.Semaphore(6)` per `data_pipeline.md` §1.
5. IF the gap exceeds the maximum single-request duration for the base bar interval (per `MAX_DURATION_MAP` in `src/core/const.py`), THEN THE GapFillCoordinator SHALL chunk the request into compliant windows walking backwards from the current time per `data_pipeline.md` §3, where the final (earliest) chunk's start is clamped to the gap start timestamp.
6. THE GapFillCoordinator SHALL stitch recovered bars into the live cache, deduplicate at boundaries using the bar's UTC timestamp as the dedup key (existing cache bars take precedence over recovered bars with the same timestamp), and trigger cascading re-aggregation of all higher timeframes per `data_pipeline.md` §14. THE GapFillCoordinator SHALL complete bar stitching and deduplication for a contract before triggering cascading re-aggregation of higher timeframes. Stitching and re-aggregation are sequential steps, not atomic.
7. WHEN re-aggregation completes for a contract, THE GapFillCoordinator SHALL verify cross-timeframe integrity for every affected higher-timeframe bar using `math.isclose(rel_tol=1e-10)` per `data_pipeline.md` §11 and Req 4.
8. THE GapFillCoordinator SHALL block ALL strategy resumption until gap-fill completes successfully for ALL subscribed contracts, or individual contracts are marked as failed per criterion 9.
9. IF any contract's gap-fill fails after exhausting retries as defined by the per-error-code `max_retries` field in `IBKR_ERROR_POLICIES` (e.g., code 162: 1 retry after 60s backoff, code 321: 3 retries after 30s backoff), THEN THE GapFillCoordinator SHALL log a CRITICAL message with domain tag `[SYSTEM.DATA]` including the contract identifier and error code, leave that contract's strategies paused, and proceed with remaining contracts.
10. THE GapFillCoordinator SHALL NOT block the asyncio event loop during gap-fill — all pacing delays use `await asyncio.sleep()` and all historical data collection uses `await` on the gateway's async methods per `data_pipeline.md` §14.
11. THE GapFillCoordinator SHALL process gap-fill requests in alphabetical order by symbol for deterministic, reproducible behavior.
12. IF the cross-timeframe integrity verification in criterion 7 fails for a contract after re-aggregation, THEN THE GapFillCoordinator SHALL log a CRITICAL message with domain tag `[SYSTEM.DATA]`, leave that contract's strategies paused, and proceed with remaining contracts.
13. WHEN gap-fill completes (all contracts either succeeded or failed), THE GapFillCoordinator SHALL log an INFO message with domain tag `[SYSTEM.DATA]` summarizing the result: total contracts attempted, number succeeded, number failed, and total elapsed wall-clock seconds.

---

### Requirement 8: Gateway Integration

**User Story:** As a live system component, I want the feed manager to integrate cleanly with the existing IBKRGateway via its consumer registration mechanism, so that tick events flow through the established janus bridge without introducing new threading patterns.

#### Acceptance Criteria

1. THE FeedManager SHALL register as a consumer on the gateway using `gateway.register_consumer()` with the consumer name `"feed_manager"` and event types: `tick_price`, `tick_size`, `error`, `contract_details`, `contract_details_end`, `reconnection_complete`, `historical_data`, `historical_data_end`, `connection_closed`.
2. THE FeedManager SHALL receive events via its registered `asyncio.Queue` (maxsize=10000) from the gateway's dispatcher. The FeedManager SHALL NOT access janus queues directly per `tech_constraints.md` §2.
3. THE FeedManager SHALL route `tick_price` and `tick_size` events to the correct BarAccumulator by matching the event's `req_id` field to the subscription record stored at subscription time.
4. THE FeedManager SHALL allocate request IDs from the `RequestIdDispenser` in `LiveContext` per `data_pipeline.md` §6.
5. THE FeedManager SHALL call gateway outbound methods (`request_market_data`, `cancel_market_data`) directly from the asyncio thread per `tech_constraints.md` §2.
6. THE FeedManager SHALL accept the gateway instance via constructor injection — not import it from `src/gateway/` per `architecture.md` §4.
7. WHEN a `connection_closed` event is received, THE FeedManager SHALL pause tick processing, retain all subscription records for reconnection replay, and mark all active feeds as stale.
8. IF the FeedManager receives an `error` event with a `req_id` matching an active subscription, THEN THE FeedManager SHALL classify the error using `IBKR_ERROR_POLICIES` and execute the handling action per the policy's action field (fatal errors: mark the subscription as failed and log CRITICAL; transient errors: log at WARNING and allow retry on next occurrence).

---

### Requirement 9: RTH Boundary Determination

**User Story:** As a live system, I want RTH boundaries derived from IBKR contract details, so that placeholder bar generation and staleness detection operate only during actual trading hours.

#### Acceptance Criteria

1. THE FeedManager SHALL request contract details via the gateway's `request_contract_details` method before activating a feed subscription, to obtain `tradingHours`, `liquidHours`, and `timeZoneId` fields from the response.
2. THE FeedManager SHALL parse the `tradingHours` string into a list of UTC `(start, end)` session tuples using the `parse_trading_hours()` function from `src/data/historical/normalizer.py`, passing the contract's `timeZoneId` as the timezone parameter.
3. THE FeedManager SHALL cache the parsed RTH schedule per contract for the lifetime of the subscription (contract details are session-static and do not need re-fetching unless the subscription is dropped and re-created).
4. THE FeedManager SHALL use the cached RTH schedule to determine whether the current UTC time falls within a trading session for placeholder generation (Req 2.10) and staleness checks (Req 6.1).
5. IF contract details retrieval fails (gateway error or timeout after 30 seconds) or returns an empty `tradingHours` string, THEN THE FeedManager SHALL log a WARNING with domain tag `[SYSTEM.DATA]` including the contract identifier and failure reason, and fall back to US equity RTH (09:30–16:00 US/Eastern, converted to UTC) as a safe default.
6. IF the `parse_trading_hours()` function returns an empty list for a non-empty `tradingHours` string (malformed data from IBKR), THEN THE FeedManager SHALL log a WARNING with domain tag `[SYSTEM.DATA]` and apply the same US equity RTH fallback as criterion 5.

---

### Requirement 10: Last-Price Accessibility

**User Story:** As a downstream consumer (price cap guard in Feature 4.4, mark-to-market in Feature 5.4), I want to query the latest tick price for any subscribed contract, so that I do not need a separate feed subscription for price lookups.

#### Acceptance Criteria

1. THE FeedManager SHALL maintain the latest LAST tick price per subscribed contract, updated on every `tickPrice` event with tick type LAST (4).
2. THE FeedManager SHALL expose a synchronous method `get_last_price(contract_key) -> float | None` that returns the latest cached price, or `None` if no tick has been received for that contract key or if the contract key has no active subscription.
3. THE FeedManager SHALL expose a synchronous method `get_last_price_time(contract_key) -> datetime | None` that returns the UTC-aware timestamp of the latest cached price, or `None` under the same conditions as criterion 2.
4. WHEN a feed subscription's reference count reaches zero and the feed is cancelled, THE FeedManager SHALL evict the cached last price and the cached last timestamp for that contract key as a single atomic operation — both values are cleared together, never independently — so that subsequent `get_last_price` and `get_last_price_time` calls return `None`.
5. WHEN a subscription becomes inactive (reference count reaches zero), THE FeedManager SHALL immediately return `None` from `get_last_price()` and `get_last_price_time()` for that contract key, even if cached data still exists in memory prior to eviction completing.
6. WHILE the gateway is in RECONNECTING state, THE FeedManager SHALL continue returning the previously cached last price and timestamp (stale data is preferable to no data for mark-to-market), and SHALL NOT clear the price cache until the subscription itself is explicitly removed.

---

### Requirement 11: Daily Strategy Bar Visibility

**User Story:** As a daily strategy developer, I want yesterday's completed daily bar visible at wake time (15:50 ET) but NOT today's incomplete bar, so that my signals never suffer from lookahead bias.

#### Acceptance Criteria

1. WHILE the current trading session is in progress, THE TimeframeAggregator SHALL NOT expose today's in-progress daily bar to any consumer per `data_pipeline.md` §12.
2. THE TimeframeAggregator SHALL emit the daily bar only after the final base bar of the RTH session closes (where RTH session end is determined from the contract's parsed `tradingHours` per Requirement 9) per `data_pipeline.md` §9.
3. WHEN a daily strategy wakes at 15:50 ET, THE TimeframeAggregator SHALL make available the prior completed trading day's bar (e.g., Friday's bar on Monday) plus all historical daily bars in the rolling window.
4. IF the rolling daily bar window is empty at daily strategy wake time (e.g., first startup before any daily bar has completed or before gap-fill has delivered daily data), THEN THE FeedManager SHALL delay bar event delivery to the daily strategy's queue until the prior day's bar becomes available (e.g., via gap-fill) or a configurable timeout (default: 120 seconds) expires. IF the timeout expires without the bar becoming available, THEN THE FeedManager SHALL skip the wake cycle for that strategy and log a WARNING with domain tag `[SYSTEM.DATA]` including the strategy name and the reason for skipping.

---

### Requirement 12: Gateway Outbound Method Prerequisites

**User Story:** As a feed manager, I need `request_historical_data` and `request_contract_details` outbound wrappers on the gateway, so that gap-fill and RTH determination can call the gateway using the established rate-limited, precondition-checked pattern.

#### Acceptance Criteria

1. THE IBKRGateway SHALL provide an `async request_historical_data()` method wrapping `EClient.reqHistoricalData()` that performs connection-state and kill-switch precondition checks via `_check_outbound_preconditions()` and acquires the rate limiter via `_acquire_rate_limit()` before delegating to `EClient.reqHistoricalData()`. The method SHALL accept parameters: `req_id` (int), `contract`, `end_date_time` (str), `duration_str` (str), `bar_size_setting` (str), `what_to_show` (str), `use_rth` (int), `format_date` (int), and `keep_up_to_date` (bool), passing them through to the underlying `EClient` call.
2. THE IBKRGateway SHALL provide an `async request_contract_details()` method wrapping `EClient.reqContractDetails()` that performs the same precondition checks and rate limiting as criterion 1 before delegating to `EClient.reqContractDetails()`. The method SHALL accept parameters: `req_id` (int) and `contract`, passing them through to the underlying `EClient` call.
3. THE IBKRGateway SHALL include `request_historical_data` and `request_contract_details` as public methods on the `IBKRGateway` class. Both methods SHALL be re-exported via the package `__all__` in `src/gateway/__init__.py` only if they are consumed as `from src.gateway import X` by external packages; otherwise, they are accessible as methods on the injected gateway instance per the existing pattern.

---

## Non-Functional Requirements

### NFR-1: Performance — Tick Processing Latency
THE FeedManager SHALL process a tick event (receive from queue, route to accumulator, update bar state) within 1 millisecond under normal load (up to 100 ticks/second across all instruments).

### NFR-2: Memory — Rolling Window Bound
THE FeedManager SHALL bound memory usage per (contract, timeframe) rolling window to `min_warmup_bars + 50` bars. Older bars are evicted as new bars are appended.

### NFR-3: Reliability — No Data Loss During Normal Operation
THE FeedManager SHALL NOT drop or corrupt bar data during normal operation (no disconnection, no staleness). Every tick received during RTH must be reflected in the corresponding bar.

### NFR-4: Observability — Structured Logging
THE FeedManager, BarAccumulator, TimeframeAggregator, and GapFillCoordinator SHALL log all significant events using `logging.getLogger(__name__)` with the `[SYSTEM.DATA]` domain tag. Levels: DEBUG for tick-level updates, INFO for bar completions and subscription changes, WARNING for staleness and placeholder generation, ERROR for contiguity failures, CRITICAL for cross-timeframe verification failures.

### NFR-5: Testability — Mock-First Design
All classes SHALL accept external dependencies (gateway, config, request ID dispenser) via constructor injection. No class SHALL import from `src/gateway/` directly. Tests SHALL inject mock gateway instances and synthetic tick events without requiring a live TWS connection.

### NFR-6: Cross-Platform Compatibility
All file paths used for any logging or state SHALL use `pathlib.Path`. No OS-specific code without `sys.platform` guards. Async timers SHALL use `asyncio.get_event_loop().call_later()` or equivalent platform-portable mechanisms.

### NFR-7: Dual-Process Isolation
All subscription state, bar caches, and rolling windows are in-memory per-process. Two simultaneous processes (live + paper) operating on the same machine SHALL NOT share or interfere with each other's feed state.

---

## Edge Cases & Failure Modes

### EC-1: Zero-tick bar period
No ticks received during an entire bar period. BarAccumulator generates a synthetic placeholder bar with previous close as OHLC, volume 0.0, `synthetic=True`. If no previous bar exists (first bar after startup), skip placeholder and log WARNING.

### EC-2: First tick after startup
No historical context exists. The first tick opens the first bar. No placeholder is generated before the first real bar completes.

### EC-3: Tick arrives exactly on bar boundary
The tick belongs to the NEW bar period (the closing boundary is exclusive). The previous bar closes with whatever state it had; the boundary tick opens the new bar.

### EC-4: Burst of ticks after silence
Multiple ticks arrive in rapid succession after a quiet period. All ticks within the current bar period update the same in-progress bar normally.

### EC-5: Feed subscription at 100-line cap
`FeedManager.subscribe()` is called when 100 feeds are already active. The call raises a descriptive error. No feed is subscribed. The caller must release an existing feed first.

### EC-6: Duplicate subscription request
A second consumer requests a feed for a contract that already has an active subscription. Reference count increments. No duplicate `reqMktData` call. Ticks are routed to both consumers' accumulators.

### EC-7: Reconnection with long gap (>1 week for 5-min bars)
Gap exceeds `MAX_DURATION_MAP["5 mins"]` (1 week). GapFillCoordinator chunks the request into compliant windows, walking backwards from current time with 11-second pacing between chunks.

### EC-8: Gap-fill historical data contains bars already in cache
Deduplication at stitch boundary — bars with timestamps already present in the cache are dropped. Only genuinely missing bars are inserted.

### EC-9: RTH transition during bar period
A bar period spans the RTH open or close boundary. The bar accumulates ticks that arrive during RTH portions. No special handling — the wall-clock timer closes the bar at its normal boundary regardless of RTH transition.

### EC-10: Cross-timeframe verification failure
The aggregated bar does not match the deterministic fold of its constituents. The bar is discarded, re-aggregation is attempted from retained constituent bars. If re-aggregation also fails, strategies on that instrument/timeframe are paused and CRITICAL is logged.

### EC-11: Staleness during non-RTH
No staleness detection outside RTH. Zero ticks outside RTH are expected and do not trigger staleness.

### EC-12: Gateway error on reqMktData (code 354 — not subscribed)
Fatal per-contract error. Subscription marked as failed. Operator notified. No retry — per IBKR_ERROR_POLICIES classification.

### EC-13: Concurrent gap-fill requests hit 6-concurrent semaphore limit
The 7th request waits for a semaphore slot. The 11-second pacing delay naturally limits concurrency below 6 in most cases. The semaphore is the safety net.

### EC-14: Gap-fill request returns error 162 (pacing violation)
Wait 60 seconds per IBKR_ERROR_POLICIES, retry once. Second failure: skip chunk, record gap, continue with next chunk.

### EC-15: Consumer queue full during bar delivery
Bar event dropped for that consumer only. WARNING logged with consumer name and queue size. Other consumers unaffected. Existing pattern from gateway's dispatcher.

### EC-16: Strategy paused — data continues
Per `contracts.md` §13, paused strategies receive market data but not signals. The FeedManager continues delivering bars to paused strategy queues. The Strategy Dispatcher (Feature 5.1) decides whether to call `generate_signals()`.

### EC-17: Multiple strategies same contract different timeframes
One base feed, one BarAccumulator. TimeframeAggregator produces bars at each required timeframe. Each strategy's queue receives only bars at its subscribed timeframe.

### EC-18: Daily strategy scheduling interaction
Daily bars emitted only after RTH session close. Daily strategies wake at 15:50 ET and see yesterday's bar + all history. Today's daily bar is NOT visible until the session ends, per `data_pipeline.md` §12 and §15.

### EC-19: tickSize-only bar period
Only `tickSize` events arrive during a bar period with no `tickPrice` LAST events. The BarAccumulator treats this as a zero-tick period and generates a synthetic placeholder bar. Volume from the tickSize events is discarded for that period since no valid price context exists.

### EC-20: Invalid OHLCV values from aggregation input
A base bar with negative price, NaN, Inf, or high < low arrives at the TimeframeAggregator. The bar is discarded with a WARNING log. The aggregation buffer is not corrupted. If the discarded bar was the final constituent bar, the aggregated bar emission is delayed until a replacement valid bar arrives.

---

## Acceptance Criteria (Summary — Binary Pass/Fail)

| ID | Criterion | Traces To |
|---|---|---|
| AC-1 | A BarAccumulator receiving 10 ticks across 2 bar periods produces exactly 2 completed bars with correct OHLCV values | Req 2 |
| AC-2 | A bar period with zero ticks produces a synthetic placeholder with previous close as OHLC and volume 0.0 | Req 2.8 |
| AC-3 | Subscribing the same contract twice increments the reference count and does NOT issue a second reqMktData | Req 1.2 |
| AC-4 | Releasing both subscriptions triggers cancelMktData exactly once | Req 1.3 |
| AC-5 | Attempting subscription #101 raises an error referencing the 100-line cap | Req 1.4 |
| AC-6 | A TimeframeAggregator for 15-min bars emits one bar after exactly 3 base (5-min) bars close | Req 3.2, 3.3 |
| AC-7 | The emitted 15-min bar's OHLCV matches the deterministic fold of 3 constituent bars within rel_tol=1e-10 | Req 4.1, 4.2 |
| AC-8 | When cross-timeframe verification fails, the bar is discarded, re-aggregation is attempted, and CRITICAL is logged | Req 4.3 |
| AC-9 | A feed with no ticks for 2× base interval during RTH triggers staleness detection | Req 6.1, 6.2 |
| AC-10 | After reconnection, gap-fill requests respect 11-second pacing and 6-concurrent limits | Req 7.3, 7.4 |
| AC-11 | ALL symbols must complete gap-fill before any strategy receives a resume signal | Req 7.8 |
| AC-12 | Bars delivered to consumer queues have contiguous timestamps with no gaps | Req 5.2 |
| AC-13 | The rolling bar window does not exceed `min_warmup_bars + 50` bars | Req 5.5, NFR-2 |
| AC-14 | No placeholder bars are generated outside RTH when `allow_outside_rth` is false | Req 2.10 |
| AC-15 | `get_last_price()` returns the most recent LAST tick price for a subscribed contract | Req 10.1, 10.2 |
| AC-16 | Today's daily bar is NOT visible until after the RTH session close | Req 11.1, 11.2 |
| AC-17 | Bar timestamps are UTC-normalized | Req 2.11 |
| AC-18 | FeedManager registers as a gateway consumer for the correct event types | Req 8.1 |
| AC-19 | WHEN gap exceeds max single-request duration, gap-fill chunks the request into compliant windows | Req 7.5 |
| AC-20 | FOR ALL completed bars, the bar's OHLCV values satisfy: high >= max(open, close) AND low <= min(open, close) AND volume >= 0.0 (invariant property) | Req 2 |
| AC-21 | FOR ALL synthetic bars, `synthetic == True` AND volume == 0.0 AND open == high == low == close (invariant property) | Req 2.8 |
| AC-22 | FOR ALL aggregated bars, the OHLCV fold matches the constituent bars (round-trip property: fold(constituents) == aggregated_bar) | Req 4.1 |
| AC-23 | WHEN a bar is added to the rolling window and then retrieved via `get_bar_window()`, the bar appears in the returned DataFrame (round-trip property) | Req 5.7 |
| AC-24 | A bar period with only tickSize events (no tickPrice LAST) produces a synthetic placeholder, not a real bar | Req 2.7, 2.8 |
| AC-25 | A base bar with NaN/Inf/negative price or high < low is discarded by the TimeframeAggregator with WARNING | Req 3.10 |
| AC-26 | When a subscription becomes inactive, get_last_price() immediately returns None | Req 10.4, 10.5 |
| AC-27 | Price and timestamp cache eviction for a cancelled subscription is atomic | Req 10.4 |
| AC-28 | IF prior day's daily bar is unavailable at wake time, delivery is delayed up to 120s before skipping | Req 11.4 |
