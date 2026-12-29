# Implementation Plan: Universe Live Execution Path (Feature 8.2)

## Overview

A pre-task (Task 0) first wires all Phase 4-5 infrastructure into `live.py` — RiskGate, CapitalAllocator, ParquetStore, FeedManager, StrategyDispatcher, DriftMonitor, and the `asyncio.TaskGroup` migration. These components were built and tested in isolation by Features 4.1-5.5 but were not yet connected in the entry point. Leaf-first implementation delivering the `UniverseRebalanceScheduler`, `EODRefreshTask`, `_SnapshotCollector`, and `_DeltaComputationEngine` in `src/execution/universe_scheduler.py`, along with backward-compatible modifications to `RiskGate.evaluate()` (universe gate-skipping), `ExecutionManager.submit_signal()` (rebalance_id passthrough), and `BaseUniverseStrategy` (bracket_policy property). Layer 0 extends `ExecutionConfig` with 15 new universe-specific fields and creates the internal dataclass stubs. Layer 1 modifies existing modules (risk.py, execution.py, base_universe.py) to accept new parameters without breaking existing call sites. Layer 2 builds the three independent leaf components: delta computation engine (Decimal arithmetic, sell-before-buy ordering), snapshot collector (two-phase reqMktData snapshot with sentinel filtering), and EOD bar schema validator. Layer 3 assembles `EODRefreshTask` with primary refresh loop, morning retry pass, rebalance lock coordination, and gateway disconnect handling. Layer 4 builds the full `UniverseRebalanceScheduler` orchestrator: strategy discovery and activation, wake scheduling (daily/weekly/monthly with DST-aware UTC conversion), data loading with inline freshness refresh, `generate_portfolio()` invocation with `asyncio.to_thread` + timeout, bracket policy resolution, batch DAY-TIF order submission with deadline guard and rebalance_id tagging, kill switch checkpoints, and strategy isolation protocol. Layer 5 integrates universe strategy positions into boot reconciliation and wires the scheduler and EOD task into `live.py`'s `asyncio.TaskGroup`. Layer 6 adds `--universe` CLI arguments to `research.py download` and `research.py update`. Layer 7 updates package exports and runs the full coverage verification gate. Property-based tests (Hypothesis) validate all 18 correctness properties from the design document — one property test per property.

## Tasks

- [x] 0. Pre-Task — Wire all Phase 4-5 infrastructure into live.py
  - [x] 0.1 Wire `RiskGate` into `ExecutionManager` in `live.py`
    - Import `RiskGate` from `src/execution/risk`
    - Instantiate `RiskGate(config=config, kill_switch_event=kill_switch_event, rate_limiter=rate_limiter, capital_checker=capital_allocator)` — `rth_checker` left as `None` for now (Feature 4.3 RTH checker integration is not yet needed for universe strategies)
    - Replace `ExecutionManager(..., risk_gate=None, ...)` with `ExecutionManager(..., risk_gate=risk_gate, ...)`
    - Remove the `# type: ignore[arg-type]` comment on the risk_gate parameter
    - Verify existing tests still pass — the RiskGate was already tested in isolation (Feature 4.4), this is pure wiring
    - _Requirements: Feature 4.4 (Execution Manager &amp; Risk Gate) live.py integration_
    - **Requirement Trace**: Feature 4.4 integration (prerequisite for Req 8, 11)
    - **Files Modified**: `live.py`
    - **Dependencies**: None (RiskGate class already exists)
    - **Testing Criteria**: `ruff check live.py && pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Low

  - [x] 0.2 Wire `CapitalAllocator` into live.py
    - Import `CapitalAllocator` from `src/execution/capital`
    - Instantiate `CapitalAllocator(config=config, ledger=ledger, kill_switch_event=kill_switch_event)` after VirtualLedger and kill_switch_event are created
    - Replace `ShutdownManager(..., capital_allocator=None, ...)` with `ShutdownManager(..., capital_allocator=capital_allocator, ...)`
    - Make `capital_allocator` available for the StrategyDispatcher and UniverseRebalanceScheduler (constructed later in the boot sequence)
    - _Requirements: Feature 5.2 (Capital Allocation &amp; Weight Binding) live.py integration_
    - **Requirement Trace**: Feature 5.2 integration (prerequisite for Req 1.7, 7.1)
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 0.1 (execution_manager exists with risk_gate)
    - **Testing Criteria**: `ruff check live.py && pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Low

  - [x] 0.3 Wire `ParquetStore` into live.py
    - Import `ParquetStore` from `src/data/historical.parquet_store`
    - Instantiate `ParquetStore(storage_root=Path(config.storage.historical_data_path).resolve())` after config is loaded
    - Make `parquet_store` available for the UniverseRebalanceScheduler and EODRefreshTask (constructed later)
    - _Requirements: Feature 8.2 Req 4.1 (data loading), Req 10.5 (EOD refresh writes)_
    - **Requirement Trace**: Prerequisite for Req 4.1, 10.5
    - **Files Modified**: `live.py`
    - **Dependencies**: None (ParquetStore class already exists)
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Low

  - [x] 0.4 Wire `FeedManager` into live.py
    - Import `FeedManager` from `src/data.live.feed_manager`
    - Instantiate `FeedManager(gateway=gateway, context=context)` after gateway connection is established
    - Register the FeedManager's own consumer queue with the gateway via `gateway.register_consumer()` for tick and bar events
    - Make `feed_manager` available for the StrategyDispatcher (constructed in Task 0.6)
    - _Requirements: Feature 4.3 (Live Market Data Feed &amp; Bar Aggregator) live.py integration_
    - **Requirement Trace**: Feature 4.3 integration (prerequisite for single-symbol tick-based dispatch)
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 0.1 (gateway connected)
    - **Testing Criteria**: `ruff check live.py && pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 0.5 Introduce `asyncio.TaskGroup` in live.py and migrate existing tasks
    - Replace the existing `dispatcher_task = asyncio.create_task(gateway.run_dispatcher())` pattern with an `async with asyncio.TaskGroup() as tg:` block
    - Migrate the gateway dispatcher: `tg.create_task(gateway.run_dispatcher())`
    - Keep the kill switch monitor as a standalone `create_task()` BEFORE the TaskGroup block — it needs to outlive the TaskGroup since it triggers `sys.exit(1)`
    - Verify that the shutdown manager's reference to the dispatcher task still works with the TaskGroup pattern
    - Run the existing `live.py` test suite to verify zero regressions — the TaskGroup migration is a behavioral no-op
    - _Requirements: Req 1.4 (TaskGroup hosting per tech_constraints.md §2)_
    - **Requirement Trace**: Req 1.4
    - **Files Modified**: `live.py`
    - **Dependencies**: Tasks 0.1-0.4 (all infrastructure wired)
    - **Testing Criteria**: `ruff check live.py && pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 0.6 Wire `StrategyDispatcher` into live.py TaskGroup
    - Import `StrategyDispatcher` from `src/execution/dispatcher`
    - Instantiate `StrategyDispatcher(context=context, feed_manager=feed_manager, execution_manager=execution_manager, state_persistence=state_persistence, gateway=gateway, kill_switch_event=kill_switch_event, capital_allocator=capital_allocator, notifier=None)`
    - Add as a peer task in the TaskGroup: `tg.create_task(dispatcher.run(shutdown_event))`
    - Update `ShutdownManager(..., dispatcher=dispatcher, ...)` to pass the real StrategyDispatcher instance instead of `None`
    - _Requirements: Feature 5.1 (Strategy Dispatcher &amp; Computation Budget) live.py integration_
    - **Requirement Trace**: Feature 5.1 integration
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 0.4 (FeedManager wired), Task 0.5 (TaskGroup exists)
    - **Testing Criteria**: `ruff check live.py && pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 0.7 Wire `DriftMonitor` into live.py
    - Import `DriftMonitor` from `src/execution/drift`
    - Instantiate `DriftMonitor(context=context, state_persistence=state_persistence, execution_manager=execution_manager, capital_allocator=capital_allocator, dispatcher=dispatcher, notifier=None)`
    - The DriftMonitor is not a background task — it's invoked by the StrategyDispatcher on end-of-session evaluation. Make it available via `dispatcher` or a direct reference.
    - _Requirements: Feature 5.3 (Live Drift Monitor) live.py integration_
    - **Requirement Trace**: Feature 5.3 integration
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 0.6 (StrategyDispatcher wired)
    - **Testing Criteria**: `ruff check live.py && pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Low

  - [x] 0.8 Write integration smoke test verifying the full Phase 4-5 wiring
    - Test that `_run_gateway()` can be called with a mock gateway (no real TWS) and successfully instantiates all components: RiskGate, CapitalAllocator, ParquetStore, FeedManager, StrategyDispatcher, DriftMonitor, ExecutionManager (with real risk_gate), KillSwitchMonitor, ShutdownManager
    - Verify no import errors or constructor failures
    - Verify TaskGroup starts and can be cleanly shut down via shutdown_event
    - This is a wiring verification test, not a behavioral test — it confirms all components can coexist without import or instantiation errors
    - **Requirement Trace**: All Phase 4-5 integrations
    - **Files Modified**: `tests/unit/gateway/test_live_entry.py` (extend existing)
    - **Dependencies**: Tasks 0.1-0.7
    - **Testing Criteria**: `pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Medium

- [x] 0a. Checkpoint — Verify Pre-Task
  - [x] Run: `pytest tests/unit/gateway/test_live_entry.py tests/unit/execution/test_execution.py tests/unit/execution/test_risk.py -v --tb=short && ruff check live.py`
  - [x] Ensure ALL existing tests still pass (zero regressions from wiring). The pre-task is purely additive — it connects existing, tested components. If any test fails, the wiring introduced a configuration incompatibility that must be resolved before proceeding.

- [x] 1. Layer 0 — Config extensions and internal data models (zero internal dependencies)
  - [x] 1.1 Extend `ExecutionConfig` with universe strategy fields in `src/core/config.py`
    - Add `UniverseBracketOverrideConfig(BaseModel)` with `model_config = {"frozen": True}`, fields: `bracket_policy: Literal["exempt", "atr_bracket"]`, `atr_period: int = Field(default=14, ge=2)`, `stop_loss_atr_multiplier: float = Field(default=2.0, gt=0.0)`, `take_profit_atr_multiplier: float = Field(default=3.0, gt=0.0)`
    - Add 15 fields to `ExecutionConfig`: `universe_strategies`, `daily_wake_time_et`, `weekly_rebalance_day`, `order_submission_deadline_et`, `eod_refresh_time_et`, `eod_refresh_enabled`, `snapshot_timeout_sec`, `snapshot_failure_alert_threshold_pct`, `stale_inline_refresh_max`, `min_fresh_data_pct`, `universe_bracket_overrides`, `eod_refresh_retry_time_et`, `eod_refresh_retry_enabled` — types, defaults, and constraints per design.md §11 Config Extensions
    - Add `@model_validator(mode="after")` named `_validate_universe_times` enforcing: (a) `daily_wake_time_et` strictly before `order_submission_deadline_et`, (b) `eod_refresh_time_et` strictly after `order_submission_deadline_et`, (c) when `eod_refresh_retry_enabled` is True `eod_refresh_retry_time_et` strictly before `daily_wake_time_et`, (d) all four HH:MM fields match `^([01]\d|2[0-3]):[0-5]\d$`, (e) each entry in `universe_strategies` matches `^[a-z][a-z0-9_]{0,63}$` with no path separators or dots — raise `ConfigurationError` on any violation
    - Add warning log at config load if any `universe_strategies` entry is missing from `capital.strategy_weights`
    - _Requirements: Req 16.1, 16.2, 16.3, 16.4, 16.5, 16.6, 16.7_
    - **Requirement Trace**: Req 16.1, 16.2, 16.3, 16.4, 16.5, 16.6, 16.7
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x] 1.2 Create `src/execution/universe_scheduler.py` module stub with internal dataclasses
    - Create module file with module-level docstring, imports, logger, `_DOMAIN` extra, and initial `__all__` list
    - Add `_BracketConfig` frozen dataclass: `atr_period: int = 14`, `stop_loss_atr_multiplier: float = 2.0`, `take_profit_atr_multiplier: float = 3.0`
    - Add `_DeltaOrder` frozen dataclass: `symbol: str`, `action: str` (BUY/SELL), `quantity: Decimal` (absolute unsigned), `limit_price: Decimal` (snapshot price), `rebalance_id: str`
    - Add `_ActiveUniverseStrategy` mutable dataclass: `instance: BaseUniverseStrategy`, `name: str`, `universe_symbols: list[str]`, `rebalance_frequency: str`, `min_warmup_bars: int`, `bracket_policy: str` (resolved), `bracket_config: _BracketConfig | None`, `next_wake_utc: datetime | None`, `consecutive_failures: int = 0`
    - _Requirements: Req 1.8, 7.4 (DeltaOrder), 17.1 (BracketConfig)_
    - **Requirement Trace**: Req 1.8, 7.4, 17.1
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Write unit tests for config validation rules
    - Test valid default config loads without error
    - Test `daily_wake_time_et` after `order_submission_deadline_et` raises `ConfigurationError`
    - Test `eod_refresh_time_et` before `order_submission_deadline_et` raises `ConfigurationError`
    - Test `eod_refresh_retry_time_et` after `daily_wake_time_et` when retry enabled raises `ConfigurationError`
    - Test invalid HH:MM format (e.g. `"25:00"`, `"1:30"`, `"abc"`) raises `ConfigurationError`
    - Test `universe_strategies` entry with path separator or dots raises `ConfigurationError`
    - Test `weekly_rebalance_day` out of range 0-4 raises validation error
    - Test `min_fresh_data_pct` at boundary values (0.0 rejected as gt=0.0, 100.0 accepted)
    - Test warning log when `universe_strategies` entry missing from `capital.strategy_weights`
    - _Requirements: Req 16.1, 16.2, 16.3, 16.4, 16.5, 16.6, 16.7_
    - **Requirement Trace**: Req 16.1, 16.2, 16.3, 16.4, 16.5, 16.6, 16.7
    - **Files Modified**: `tests/unit/core/test_config_universe.py`
    - **Dependencies**: Task 1.1
    - **Testing Criteria**: `pytest tests/unit/core/test_config_universe.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 1.4 Write property test for Property 15: Config validation — wake before deadline
    - **Property 15: Config validation — wake before deadline**
    - Generate random HH:MM pairs via Hypothesis; verify `ConfigurationError` raised if and only if wake ≥ deadline
    - Minimum 100 iterations
    - **Validates: Requirements 16.2**
    - **Files Modified**: `tests/unit/core/test_config_universe_props.py`
    - **Dependencies**: Task 1.1
    - **Testing Criteria**: `pytest tests/unit/core/test_config_universe_props.py -v --no-header`
    - **Estimated Complexity**: Low

- [x] 2. Checkpoint — Verify Layer 0
  - Run: `pytest tests/unit/core/test_config_universe.py tests/unit/core/test_config_universe_props.py -v --tb=short && ruff check src/core/config.py src/execution/universe_scheduler.py`
  - Ensure all tests pass, ask the user if questions arise.

- [x] 3. Layer 1 — Backward-compatible modifications to existing modules
  - [x] 3.1 Add `bracket_policy` property to `BaseUniverseStrategy` in `src/strategy/base_universe.py`
    - Add non-abstract `@property` returning `str` with default `"exempt"`
    - Docstring: strategy may override to return `"atr_bracket"` for dynamic ATR-based brackets
    - No existing tests should break — new property with default value
    - _Requirements: Req 17.1 (step b in resolution order)_
    - **Requirement Trace**: Req 17.1
    - **Files Modified**: `src/strategy/base_universe.py`
    - **Dependencies**: None (existing module)
    - **Testing Criteria**: `ruff check src/strategy/base_universe.py && pytest tests/unit/strategy/test_base_universe.py -v --no-header`
    - **Estimated Complexity**: Low

  - [x] 3.2 Add `strategy_type` parameter to `RiskGate.evaluate()` in `src/execution/risk.py`
    - Add keyword-only parameter `strategy_type: str = "single_symbol"` to the existing `evaluate()` signature
    - When `strategy_type == "universe"`: (a) skip Gate 3 (no-fly zone) with DEBUG log `"skipped for universe strategy"`, (b) skip Gate 4 (signal freshness) with DEBUG log, (c) skip Gate 9 (bracket check) when `bracket_policy == BracketPolicy.EXEMPT` with DEBUG log
    - Log `strategy_type` in every rejection and gate-skip log entry
    - All existing call sites use the default `"single_symbol"` — zero behavioral change for single-symbol strategies
    - The existing `# noqa: PLR0913` on `evaluate()` already suppresses the too-many-arguments warning — no new suppression comment needed when adding the 18th parameter
    - _Requirements: Req 11.1, 11.2, 11.3_
    - **Requirement Trace**: Req 11.1, 11.2, 11.3
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 1.1 (config fields exist for reference)
    - **Testing Criteria**: `ruff check src/execution/risk.py && pytest tests/unit/execution/test_risk.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Add `rebalance_id` column to order_audit DDL and extend `ExecutionManager.submit_signal()` parameters
    - Add `rebalance_id TEXT` column (NULLable) to `_ORDER_AUDIT_DDL` after the `rejection_reason` column
    - Add idempotent migration in `initialize_audit_db()`: `ALTER TABLE order_audit ADD COLUMN rebalance_id TEXT` wrapped in try/except `sqlite3.OperationalError` (column already exists)
    - Add keyword-only parameters to `submit_signal()`: `rebalance_id: str | None = None` and `strategy_type: str = "single_symbol"`
    - Pass `strategy_type` through to `self._risk_gate.evaluate()` call
    - Include `rebalance_id` in the write-ahead INSERT and SUBMITTED UPDATE SQL statements:
      - The write-ahead INSERT in `submit_signal()` (~line 1088): add `rebalance_id` to the column list and parameter tuple
      - The SUBMITTED UPDATE in `submit_signal()` (~line 1188): no change needed (UPDATE by order_id, rebalance_id already set in INSERT)
      - The kill switch reconciliation INSERT (~line 2002): add `rebalance_id` to the column list (pass None for kill-switch-originated orders)
    - Existing callers are unaffected — both new params have defaults
    - _Requirements: Req 15.2, 15.3, 11.1 (strategy_type passthrough)_
    - **Requirement Trace**: Req 15.2, 15.3, 11.1
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 3.2 (risk gate accepts strategy_type)
    - **Testing Criteria**: `ruff check src/execution/execution.py && pytest tests/unit/execution/test_execution.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Write unit tests for risk gate universe gate-skipping logic
    - Test `strategy_type="universe"` skips Gate 3 (no-fly zone) — order that would be rejected for single-symbol passes for universe
    - Test `strategy_type="universe"` skips Gate 4 (signal freshness) — stale signal accepted
    - Test `strategy_type="universe"` + `bracket_policy=EXEMPT` skips Gate 9 — missing brackets accepted
    - Test `strategy_type="universe"` + `bracket_policy=MANDATORY` does NOT skip Gate 9 — missing brackets still rejected
    - Test Gates 1, 2, 5, 6, 7, 8, 10 remain unchanged for `strategy_type="universe"`
    - Test `strategy_type="single_symbol"` (default) has zero behavioral change from prior tests
    - Verify DEBUG log entries for each skipped gate
    - _Requirements: Req 11.1, 11.2, 11.3_
    - **Requirement Trace**: Req 11.1, 11.2, 11.3
    - **Files Modified**: `tests/unit/execution/test_risk_universe.py`
    - **Dependencies**: Task 3.2
    - **Testing Criteria**: `pytest tests/unit/execution/test_risk_universe.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 3.5 Write property test for Property 9: Gate skipping for universe strategies
    - **Property 9: Gate skipping for universe strategies**
    - Generate random RiskGate inputs via Hypothesis; verify Gate 3 and Gate 4 always skipped when `strategy_type="universe"`, Gate 9 skipped iff `bracket_policy == EXEMPT`, all other gates evaluated normally
    - Minimum 100 iterations
    - **Validates: Requirements 11.1, 11.2**
    - **Files Modified**: `tests/unit/execution/test_risk_universe_props.py`
    - **Dependencies**: Task 3.2
    - **Testing Criteria**: `pytest tests/unit/execution/test_risk_universe_props.py -v --no-header`
    - **Estimated Complexity**: Medium

- [x] 4. Checkpoint — Verify Layer 1
  - Run: `pytest tests/unit/execution/test_risk.py tests/unit/execution/test_risk_universe.py tests/unit/execution/test_risk_universe_props.py tests/unit/execution/test_execution.py tests/unit/strategy/test_base_universe.py -v --tb=short && ruff check src/execution/risk.py src/execution/execution.py src/strategy/base_universe.py`
  - Ensure all tests pass (including all pre-existing risk gate tests — zero regressions), ask the user if questions arise.

- [x] 5. Layer 2 — Independent leaf components (depend on Layer 0 dataclasses only)
  - [x] 5.1 Implement `_DeltaComputationEngine.compute()` in `src/execution/universe_scheduler.py`
    - Static method accepting `portfolio_target: PortfolioTarget`, `snapshot_prices: dict[str, float]`, `portfolio_equity: Decimal`, `current_positions: dict[str, VirtualPosition]`, `rebalance_id: str`
    - Convert each target weight to target shares: `floor((weight * equity) / price)` — all arithmetic via `decimal.Decimal` using `to_execution_decimal()` from `src/core/precision.py`
    - Abort with empty list + error log if `portfolio_equity` ≤ 0
    - Retrieve current qty from `VirtualPosition.quantity` (already `Decimal`); compute signed delta = target - current
    - Skip zero-delta symbols with DEBUG log
    - Produce full exit delta (SELL entire position) for symbols in virtual ledger but absent from (or weight 0.0 in) `PortfolioTarget.positions`
    - For exit symbols with no snapshot price, use `VirtualPosition.avg_entry_price` as limit price with WARNING log
    - Use `math.floor()` for share quantity; skip if floor produces zero with WARNING log
    - Order result: all SELL entries before all BUY entries
    - Return `list[_DeltaOrder]` with `rebalance_id` attached to each entry
    - _Requirements: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7_
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 1.2 (_DeltaOrder dataclass)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 5.2 Implement `_SnapshotCollector` in `src/execution/universe_scheduler.py`
    - Constructor accepts `gateway`, `request_id_dispenser`, `kill_switch_event`, `shutdown_event`, `snapshot_timeout_sec`; registers a temporary per-consumer `asyncio.Queue` with the gateway's fan-out mechanism (GW-06) for `TickPriceEvent` and `TickSnapshotEndEvent` events; deregisters on completion or abort
    - `async def collect(symbols, contracts) -> dict[str, float]` — two-phase operation
    - **Issue phase**: submit `gateway.request_market_data(req_id, contract, "", snapshot=True, regulatory_snapshot=False)` sequentially through rate limiter; collect allocated `req_id` per symbol; check `kill_switch_event` and `shutdown_event` between each request
    - **Collection phase**: await `TickPriceEvent` (tickType=4 for LAST, tickType=9 for CLOSE fallback) and `TickSnapshotEndEvent` responses filtered by allocated `req_id`; use configurable `snapshot_timeout_sec` per symbol
    - Filter sentinel values: treat -1.0, ≤0.0, NaN, Inf as unavailable — apply fallback from LAST→CLOSE→failed
    - Cancel each snapshot via `gateway.cancel_market_data(req_id)` after collecting price or on timeout
    - Use `RequestIdDispenser` for all snapshot request IDs
    - On kill switch or shutdown during issue/collection: discard collected prices, attempt best-effort cancel_market_data, return empty dict
    - Log `[SYSTEM.DATA] ERROR` per failed symbol; return dict of only successful symbol→price pairs
    - _Requirements: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8_
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 1.2
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 5.3 Implement EOD bar validator `_validate_bar()` in `src/execution/universe_scheduler.py`
    - Static method or standalone function accepting `df: pd.DataFrame, symbol: str` → `bool`
    - Validate: (a) all 5 OHLCV columns present and non-null, (b) timestamp index is timezone-aware UTC, (c) open/high/low/close are positive finite floats (not NaN, not Inf, not ≤0), (d) volume is non-negative
    - Log `[SYSTEM.DATA] WARNING` with symbol and specific validation failure on rejection
    - Return `True` if all checks pass, `False` otherwise
    - _Requirements: Req 10.6_
    - **Requirement Trace**: Req 10.6
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 1.2 (module exists)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: Low

  - [x] 5.4 Write unit tests for `_DeltaComputationEngine`
    - Test basic weight→share conversion with known equity, prices, and empty positions
    - Test delta = target - current for existing positions (BUY more, SELL partial, SELL all)
    - Test full exit delta when symbol in ledger but not in PortfolioTarget
    - Test exit with no snapshot price falls back to avg_entry_price
    - Test floor(0) skip when weight too small for whole shares
    - Test empty PortfolioTarget.positions produces SELL deltas for all held symbols (go-to-cash)
    - Test zero equity aborts with empty list
    - Test Decimal isolation — no float or numpy types in intermediate values
    - _Requirements: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6_
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6
    - **Files Modified**: `tests/unit/execution/test_delta_computation.py`
    - **Dependencies**: Task 5.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_delta_computation.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 5.5 Write unit tests for `_SnapshotCollector`
    - Test successful collection for multiple symbols with mock per-consumer asyncio.Queue receiving fan-out TickPriceEvent + TickSnapshotEndEvent
    - Test LAST price fallback to CLOSE when LAST is -1.0
    - Test timeout handling — symbol excluded when no TickSnapshotEndEvent within timeout
    - Test error 354 (not subscribed) — symbol excluded with WARNING log
    - Test kill switch during issue phase aborts collection
    - Test kill switch during collection phase discards results
    - Test cancel_market_data called for each allocated req_id
    - _Requirements: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8_
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8
    - **Files Modified**: `tests/unit/execution/test_snapshot_collector.py`
    - **Dependencies**: Task 5.2
    - **Testing Criteria**: `pytest tests/unit/execution/test_snapshot_collector.py -v --no-header`
    - **Estimated Complexity**: High

  - [x] 5.6 Write property test for Property 1: Delta computation produces correct signed quantities
    - **Property 1: Delta computation produces correct signed quantities**
    - Generate random PortfolioTarget (0-20 positions, weights 0.0-1.0 summing ≤1.0), random snapshot prices (0.01-10000.0), random existing positions (-1000 to 1000 shares), random equity (1000-1000000)
    - Verify: for every symbol, `current_position + signed_delta == floor((weight * equity) / price)`
    - Minimum 100 iterations
    - **Validates: Requirements 7.1, 7.2, 7.3**
    - **Files Modified**: `tests/unit/execution/test_delta_props.py`
    - **Dependencies**: Task 5.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_delta_props.py -v -k "test_prop_1" --no-header`
    - **Estimated Complexity**: Medium

  - [x] 5.7 Write property test for Property 2: Delta ordering — sells before buys
    - **Property 2: Delta ordering — sells before buys**
    - Generate random non-empty delta lists from compute(); verify all SELL entries precede all BUY entries
    - Minimum 100 iterations
    - **Validates: Requirements 7.4, 8.9**
    - **Files Modified**: `tests/unit/execution/test_delta_props.py`
    - **Dependencies**: Task 5.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_delta_props.py -v -k "test_prop_2" --no-header`
    - **Estimated Complexity**: Low

  - [x] 5.8 Write property test for Property 3: Decimal money path isolation
    - **Property 3: Decimal money path isolation**
    - Same generators as Property 1; instrument `_DeltaComputationEngine.compute()` to verify all intermediate values (`portfolio_equity`, `target_shares`, `current_qty`, `delta`) are `decimal.Decimal` instances
    - Minimum 100 iterations
    - **Validates: Requirements 7.1 (Decimal constraint)**
    - **Files Modified**: `tests/unit/execution/test_delta_props.py`
    - **Dependencies**: Task 5.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_delta_props.py -v -k "test_prop_3" --no-header`
    - **Estimated Complexity**: Low

  - [x] 5.9 Write property test for Property 18: Full exit delta for dropped symbols
    - **Property 18: Full exit delta for dropped symbols**
    - Generate random ledger positions and PortfolioTargets where some symbols are absent or have weight 0.0; verify SELL delta equals full current position quantity for each dropped symbol
    - Minimum 100 iterations
    - **Validates: Requirements 7.5**
    - **Files Modified**: `tests/unit/execution/test_delta_props.py`
    - **Dependencies**: Task 5.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_delta_props.py -v -k "test_prop_18" --no-header`
    - **Estimated Complexity**: Low

  - [x] 5.10 Write property test for Property 13: Snapshot price extraction with sentinel filtering
    - **Property 13: Snapshot price extraction with sentinel filtering**
    - Generate random price values including -1.0, 0.0, NaN, Inf for LAST and CLOSE tick types; verify correct fallback logic: valid LAST → use LAST; invalid LAST + valid CLOSE → use CLOSE; both invalid → failed
    - Minimum 100 iterations
    - **Validates: Requirements 3.4**
    - **Files Modified**: `tests/unit/execution/test_snapshot_props.py`
    - **Dependencies**: Task 5.2
    - **Testing Criteria**: `pytest tests/unit/execution/test_snapshot_props.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 5.11 Write property test for Property 11: EOD bar validation before ParquetStore write
    - **Property 11: EOD bar validation before ParquetStore write**
    - Generate random DataFrames with valid and invalid combinations (missing columns, null values, non-UTC timestamps, negative prices, negative volume); verify bar written iff all checks pass, discarded otherwise
    - Minimum 100 iterations
    - **Validates: Requirements 10.6**
    - **Files Modified**: `tests/unit/execution/test_eod_validation_props.py`
    - **Dependencies**: Task 5.3
    - **Testing Criteria**: `pytest tests/unit/execution/test_eod_validation_props.py -v --no-header`
    - **Estimated Complexity**: Medium

- [x] 6. Checkpoint — Verify Layer 2
  - Run: `pytest tests/unit/execution/test_delta_computation.py tests/unit/execution/test_delta_props.py tests/unit/execution/test_snapshot_collector.py tests/unit/execution/test_snapshot_props.py tests/unit/execution/test_eod_validation_props.py -v --tb=short && ruff check src/execution/universe_scheduler.py`
  - Ensure all tests pass, ask the user if questions arise.

- [x] 7. Layer 3 — EODRefreshTask (depends on Layer 2 validator + gateway)
  - [x] 7.1 Implement `EODRefreshTask` core refresh loop in `src/execution/universe_scheduler.py`
    - Constructor accepts `context: LiveContext`, `gateway: IBKRGateway`, `parquet_store: ParquetStore`, `kill_switch_event: asyncio.Event`, `rebalance_lock: asyncio.Lock`
    - `async def run(shutdown_event)`: main loop — sleep until `eod_refresh_time_et`, skip weekends, collect union of all universe symbols from `config.execution.universe_strategies` (deduplicated), skip if no symbols or EOD refresh disabled
    - `async def _refresh_symbols(symbols, sec_type, shutdown_event) -> tuple[int, int]`: for each symbol call `gateway.request_historical_data()` with `durationStr="1 D"`, `barSizeSetting="1 day"`, `whatToShow="TRADES"`, `useRTH=1`, `formatDate=2`, `endDateTime=""`; enforce 11-second pacing via `asyncio.sleep(11)` between calls; limit concurrent requests to 6 via `asyncio.Semaphore`; 30-second response timeout per request
    - Validate received bar via `_validate_bar()` (Task 5.3) before `ParquetStore.write()`; discard invalid bars
    - Handle error codes per data_pipeline.md §8: 162 → wait 60s, retry once; 321 → retry up to 3×, 30s waits; 366 → skip (expected gap); 354 → permanently skip for cycle
    - On gateway disconnect: abort remaining symbols without retrying, log WARNING with completed vs remaining count
    - Log `[SYSTEM.DATA] INFO` summary: total processed, successful, failed, elapsed time
    - Task cancellable during graceful shutdown
    - _Requirements: Req 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8, 10.9, 10.10, 10.12, 10.13_
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8, 10.9, 10.10, 10.12, 10.13
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 5.3 (_validate_bar), Task 1.1 (config)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 7.2 Implement morning retry pass, rebalance lock coordination, and non-interference guard
    - Add retry pass triggered at `eod_refresh_retry_time_et` (default 08:00 ET), gated by `eod_refresh_retry_enabled`
    - Retry pass checks freshness per symbol (latest bar vs T-1); only fetches symbols that failed primary refresh
    - Skip retry if all symbols fresh; log `[SYSTEM.DATA] INFO` "all symbols fresh — retry not needed"
    - Log summary of retry: retried count, succeeded, still failed; list still-stale symbols at WARNING
    - Acquire `rebalance_lock` before issuing `reqHistoricalData` calls; wait max 30 minutes for lock; skip refresh with WARNING if timeout
    - _Requirements: Req 10.11, 10.14, 10.15_
    - **Requirement Trace**: Req 10.11, 10.14, 10.15
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 7.1
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: Medium

  - [x] 7.3 Write unit tests for `EODRefreshTask`
    - Test primary refresh loop with mock gateway pushing HistoricalDataEvent + HistoricalDataEndEvent per symbol
    - Test 11-second pacing between requests (verify asyncio.sleep calls)
    - Test error code 162 → wait 60s, retry once, skip on second failure
    - Test error code 321 → retry up to 3×
    - Test error code 366 → skip with INFO log
    - Test error code 354 → skip permanently with WARNING
    - Test bar validation failure → discard and skip ParquetStore write
    - Test gateway disconnect during refresh → abort remaining, log WARNING
    - Test weekend skip (Saturday/Sunday)
    - Test rebalance lock contention — 30-minute timeout → skip refresh
    - Test morning retry pass — only retries stale symbols
    - Test retry skip when all symbols fresh
    - Test no universe strategies → skip with INFO
    - _Requirements: Req 10.1–10.15_
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8, 10.9, 10.10, 10.11, 10.12, 10.13, 10.14, 10.15
    - **Files Modified**: `tests/unit/execution/test_eod_refresh.py`
    - **Dependencies**: Task 7.1, Task 7.2
    - **Testing Criteria**: `pytest tests/unit/execution/test_eod_refresh.py -v --no-header`
    - **Estimated Complexity**: High

- [x] 8. Layer 4 — UniverseRebalanceScheduler core orchestration (depends on all lower layers)
  - [x] 8.1 Implement strategy discovery, activation, and registration
    - Constructor per design.md §1: accepts `context: LiveContext`, `execution_manager`, `state_persistence`, `capital_allocator`, `parquet_store`, `gateway`, `kill_switch_event`, `notifier`
    - `_discover_strategies()`: load each class from `config.execution.universe_strategies` via `load_strategy_class()`, filter with `issubclass(cls, BaseUniverseStrategy)`, instantiate, pass through `validate_strategy_module()` (VG-02 AST gate)
    - `_activate_strategy()`: validate `name`, `universe_symbols`, `rebalance_frequency`, `min_warmup_bars` properties; verify name in `config.capital.strategy_weights` (fail-fast if missing); call `CapitalAllocator.validate_activation(name)`; check name collision against `ExecutionManager._strategy_registry`; create DB entry if needed via `StatePersistence.register_strategy()`; transition to `"active"` via `StatePersistence.transition_state()`; register in `ExecutionManager._strategy_registry` for fill routing
    - Handle states: `"disabled"`, `"paused"`, `"isolated"`, `"flattened"` → skip with WARNING; `"active"`, `"promoted"` → proceed
    - Build `_active_universe_strategies: dict[str, _ActiveUniverseStrategy]`
    - Empty `config.execution.universe_strategies` → log INFO "No universe strategies configured", proceed to idle
    - _Requirements: Req 1.1, 1.2, 1.3, 1.6, 1.7, 1.8, 1.9, 1.10, 12.1, 12.2_
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.6, 1.7, 1.8, 1.9, 1.10, 12.1, 12.2
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 3.1 (bracket_policy property), Task 3.3 (ExecutionManager.register_strategy), Task 1.1 (config)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 8.2 Implement wake time computation and sleep-until loop
    - `_compute_next_wake(strategy, now_et) -> datetime`: compute next wake in UTC based on `rebalance_frequency` — daily (configured wake time), weekly (configured day + wake time, next trading day if weekend), monthly (first trading day of calendar month + wake time)
    - Recompute UTC offset for each wake event from `zoneinfo.ZoneInfo("US/Eastern")` to handle DST transitions
    - `_sleep_until(target_utc, shutdown_event) -> bool`: sleep with 60-second polling for `shutdown_event` and `kill_switch_event`; return `False` if interrupted
    - Weekend skip: Saturday/Sunday → advance to next Monday; log INFO with reason
    - If scheduler starts after wake time but before deadline → execute immediate rebalance (interruptible via same checkpoints as normal cycle)
    - If scheduler starts after deadline → skip to next period
    - `_already_rebalanced_today(strategy_name, rebalance_date) -> bool`: query `order_audit` for existing `rebalance_id` matching strategy name and date — double-wake prevention surviving restarts
    - Support multiple strategies with independent schedules; sequential execution for coinciding wakes in config list order; skip strategy with WARNING if deadline exceeded during sequential rebalance
    - _Requirements: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7_
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 8.1
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 8.3 Implement data loading, inline freshness refresh, and synthetic bar construction
    - Single-pass data loading loop per symbol: call `ParquetStore.read(symbol, sec_type, bar_size="1 day")`; check freshness inline (latest bar date vs T-1); optionally refresh stale symbols via `gateway.request_historical_data()` with 11-second pacing (up to `stale_inline_refresh_max` symbols); compute fresh percentage and abort if below `min_fresh_data_pct`
    - Skip symbols where `ParquetStore.read()` returns None or empty DataFrame with WARNING log
    - Construct synthetic daily bar per symbol: `open=prev_close`, `high=snapshot_price`, `low=snapshot_price`, `close=snapshot_price`, `volume=0.0`, `synthetic=True`; timestamp = current trading day 00:00 UTC; skip if prev_close is non-positive, NaN, or infinite
    - Append synthetic bar to in-memory DataFrame (NOT persisted to ParquetStore)
    - Assemble `universe_data: dict[str, pd.DataFrame]` — only symbols with valid ParquetStore data AND successful snapshot AND ≥ `min_warmup_bars` rows
    - Abort rebalance with ERROR log + Telegram CRITICAL alert if all symbols excluded
    - Check `kill_switch_event.is_set()` between inline refresh `reqHistoricalData` calls
    - If `stale_inline_refresh_max=0` → skip inline refresh, go straight to freshness percentage check
    - _Requirements: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 5.1, 5.2, 5.3, 5.4, 5.5, 5.6_
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 5.1, 5.2, 5.3, 5.4, 5.5, 5.6
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 8.1 (strategy discovery), Task 5.2 (snapshot collector)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 8.4 Implement signal generation with timeout, validation, and isolation protocol
    - Wrap `strategy.generate_portfolio(universe_data)` in `asyncio.to_thread()` then `asyncio.wait_for(timeout=config.backtest.universe_computation_timeout_sec)` — default 120s
    - Measure execution time via `time.perf_counter()`
    - Validate result via `PortfolioTarget.model_validate()`; on `ValidationError` → log ERROR, skip cycle, increment `consecutive_failures`
    - On any exception (including `asyncio.TimeoutError`) → catch, log CRITICAL with strategy name + exception type + elapsed time, skip cycle, increment `consecutive_failures`
    - On success → reset `consecutive_failures` to 0
    - Filter out positions whose symbol not in `strategy.universe_symbols` with WARNING per symbol
    - **Isolation trigger**: if `consecutive_failures` reaches 3 → execute isolation protocol: (a) transition to `isolated` via `StatePersistence`, (b) cancel all open orders via `ExecutionManager`, (c) remove from `_active_universe_strategies`, (d) deregister from `ExecutionManager._strategy_registry`, (e) log CRITICAL, (f) send HIGH-priority alert; if `isolation_count` reaches 3 → auto-transition to `disabled`
    - Do NOT halt other strategies or the entire process on single strategy failure
    - Check `kill_switch_event` before and after `generate_portfolio()`
    - _Requirements: Req 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 13.1, 13.2, 13.3, 13.4, 13.5_
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 13.1, 13.2, 13.3, 13.4, 13.5
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 8.3 (data loading provides universe_data)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 8.5 Implement bracket policy resolution and ATR bracket computation
    - Resolve bracket policy per strategy: (a) `config.execution.universe_bracket_overrides.{name}.bracket_policy` if present, (b) `strategy.bracket_policy` property, (c) `"exempt"` fallback
    - Store resolved policy + ATR config in `_ActiveUniverseStrategy` during activation (Task 8.1)
    - When `"atr_bracket"`: read ATR params from per-strategy config override or defaults (period=14, SL multiplier=2.0, TP multiplier=3.0); compute ATR from symbol's daily OHLCV via `src/indicators/core.atr()`; for BUY: `SL = price - ATR*SL_mult`, `TP = price + ATR*TP_mult`; for SELL: reverse; all prices via `to_execution_decimal()`
    - If ATR cannot be computed (insufficient data) → fallback to EXEMPT for that symbol with WARNING
    - When resizing/exiting a position with active GTC bracket children: cancel existing brackets before submitting new order
    - _Requirements: Req 17.1, 17.2, 17.3, 17.4, 17.5, 17.6, 17.7_
    - **Requirement Trace**: Req 17.1, 17.2, 17.3, 17.4, 17.5, 17.6, 17.7
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 1.1 (config with bracket overrides), Task 3.1 (bracket_policy property)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: Medium

  - [x] 8.6 Implement batch order submission with deadline guard and rebalance ID tagging
    - Generate `rebalance_id` as `uuid.uuid4().hex` at rebalance cycle start
    - Construct `SignalOutput` per delta order: `signal=1` (BUY) or `-1` (SELL), `confidence=portfolio_target.confidence`, `target_position_size=abs(delta_qty)`, `metadata=SignalMetadata(stop_loss_price=..., take_profit_price=...)` — sentinel values when EXEMPT, computed ATR values when atr_bracket
    - Submit each order via `ExecutionManager.submit_signal(strategy_name, signal, contract, last_price=float(snapshot_price), bar_close_time=now_utc, timeframe="1 day", bracket_policy=BracketPolicy.EXEMPT_or_MANDATORY, rebalance_id=rebalance_id, strategy_type="universe")`
    - Submit SELL orders before BUY orders (delta ordering from Task 5.1)
    - Check deadline (`order_submission_deadline_et`) BEFORE each individual order submission; abort remaining with CRITICAL log + Telegram alert if exceeded
    - Check deadline BEFORE starting snapshot collection; skip rebalance entirely with WARNING if already past deadline at wake time
    - If Gate 1 rejects (kill switch) → abort ALL remaining orders immediately
    - Other gate rejections → log WARNING, continue remaining orders
    - Gateway connection failure or audit write failure → abort remaining with CRITICAL + Telegram alert
    - Log INFO summary: strategy name, rebalance_id, total attempted, accepted, rejected, notional
    - _Requirements: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10, 9.1, 9.2, 9.3, 9.4, 15.1, 15.2, 15.3_
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10, 9.1, 9.2, 9.3, 9.4, 15.1, 15.2, 15.3
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 5.1 (delta engine), Task 8.4 (signal generation provides PortfolioTarget), Task 8.5 (bracket resolution), Task 3.3 (submit_signal rebalance_id param)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 8.7 Implement kill switch checkpoints and assemble `run()` main loop
    - `async def _wait_for_operational(shutdown_event) -> bool`: block until `StatePersistence.get_session_state()` returns `"operational"` — poll every 5 seconds; return `False` if interrupted by shutdown or kill switch
    - `async def run(shutdown_event)`: wait for operational → discover → activate → enter sleep-wake loop → for each wake: acquire rebalance_lock → check already-rebalanced → run rebalance cycle → release lock → compute next wake → sleep until next
    - `async def _run_rebalance_cycle(active, shutdown_event)`: orchestrate data loading → snapshot → generate_portfolio → delta computation → order submission — the full pipeline
    - Kill switch checkpoints at: (a) before each rebalance cycle, (b) before and after `generate_portfolio()`, (c) during snapshot collection, (d) before each order submission, (e) during inline refresh, (f) during sleep-until polling
    - On `shutdown_event` or `kill_switch_event` during `run()`: stop scheduling, allow in-progress rebalance to reach next checkpoint, clear `_active_universe_strategies`, log INFO with exit reason
    - Do NOT attempt restart after kill switch
    - _Requirements: Req 1.3, 1.4, 1.5, 1.11, 14.1, 14.2, 14.3, 14.4_
    - **Requirement Trace**: Req 1.3, 1.4, 1.5, 1.11, 14.1, 14.2, 14.3, 14.4
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 8.2 (wake scheduling), Task 8.6 (order submission), Task 8.4 (signal gen), Task 8.3 (data loading)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 8.8 Write property test for Property 12: Strategy name collision detection
    - **Property 12: Strategy name collision detection**
    - Generate random strategy names; register some in mock ExecutionManager._strategy_registry; verify activation refused when name collides, accepted when unique
    - Minimum 100 iterations
    - **Validates: Requirements 1.7 (step f)**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_lifecycle.py`
    - **Dependencies**: Task 8.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_lifecycle.py -v -k "test_prop_12" --no-header`
    - **Estimated Complexity**: Low

  - [x] 8.9 Write property test for Property 8: Double-wake prevention
    - **Property 8: Double-wake prevention**
    - Generate random strategy names and rebalance dates; insert order_audit rows with matching rebalance_id; verify _already_rebalanced_today returns True; verify no rebalance initiated for that period
    - Minimum 100 iterations
    - **Validates: Requirements 2.5**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_lifecycle.py`
    - **Dependencies**: Task 8.2
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_lifecycle.py -v -k "test_prop_8" --no-header`
    - **Estimated Complexity**: Medium

  - [x] 8.10 Write property test for Property 4: Synthetic bar construction invariants
    - **Property 4: Synthetic bar construction invariants**
    - Generate random previous close (0.01-10000.0) and random snapshot price (0.01-10000.0); verify bar: open==previous_close, high==snapshot_price, low==snapshot_price, close==snapshot_price, volume==0.0, synthetic==True, timestamp==current trading day 00:00 UTC
    - Minimum 100 iterations
    - **Validates: Requirements 4.3**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_data.py`
    - **Dependencies**: Task 8.3
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_data.py -v -k "test_prop_4" --no-header`
    - **Estimated Complexity**: Low

  - [x] 8.11 Write property test for Property 5: Data freshness gate — abort on insufficient coverage
    - **Property 5: Data freshness gate — abort on insufficient coverage**
    - Generate random symbol counts (1-500), random fresh/stale splits, random min_fresh_data_pct thresholds (1-100); verify rebalance aborted iff fresh_count/total < threshold
    - Minimum 100 iterations
    - **Validates: Requirements 5.3**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_data.py`
    - **Dependencies**: Task 8.3
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_data.py -v -k "test_prop_5" --no-header`
    - **Estimated Complexity**: Medium

  - [x] 8.12 Write property test for Property 14: Inline refresh pacing compliance
    - **Property 14: Inline refresh pacing compliance**
    - Generate random counts of stale symbols (1-10); instrument asyncio.sleep calls; verify at least 11 seconds between successive reqHistoricalData calls
    - Minimum 100 iterations
    - **Validates: Requirements 5.2**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_data.py`
    - **Dependencies**: Task 8.3
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_data.py -v -k "test_prop_14" --no-header`
    - **Estimated Complexity**: Medium

  - [x] 8.13 Write property test for Property 16: Consecutive failure isolation
    - **Property 16: Consecutive failure isolation**
    - Generate random sequences of success/failure outcomes for generate_portfolio(); verify isolation triggered after exactly 3 consecutive failures; verify counter resets to zero on any success
    - Minimum 100 iterations
    - **Validates: Requirements 6.4, 6.5**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_lifecycle.py`
    - **Dependencies**: Task 8.4
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_lifecycle.py -v -k "test_prop_16" --no-header`
    - **Estimated Complexity**: Medium

  - [x] 8.14 Write property test for Property 10: Bracket policy resolution order
    - **Property 10: Bracket policy resolution order**
    - Generate random config overrides (present/absent), strategy property values ("exempt"/"atr_bracket"), and system defaults; verify resolution: config > property > "exempt"
    - Minimum 100 iterations
    - **Validates: Requirements 17.1**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_execution.py`
    - **Dependencies**: Task 8.5
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_execution.py -v -k "test_prop_10" --no-header`
    - **Estimated Complexity**: Low

  - [x] 8.15 Write property test for Property 6: Kill switch halts all processing
    - **Property 6: Kill switch halts all processing**
    - Set kill_switch_event at randomized checkpoints during a rebalance cycle; verify no subsequent snapshot requests, generate_portfolio calls, or order submissions occur after the checkpoint where kill switch fired
    - Minimum 100 iterations
    - **Validates: Requirements 14.1, 14.2, 14.3**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_execution.py`
    - **Dependencies**: Task 8.7
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_execution.py -v -k "test_prop_6" --no-header`
    - **Estimated Complexity**: High

  - [x] 8.16 Write property test for Property 7: Rebalance ID uniqueness and tagging
    - **Property 7: Rebalance ID uniqueness and tagging**
    - Run multiple rebalance cycles; verify all orders within a cycle share the same rebalance_id UUID, and UUIDs are unique across cycles
    - Minimum 100 iterations
    - **Validates: Requirements 15.1, 15.2**
    - **Files Modified**: `tests/unit/execution/test_scheduler_props_execution.py`
    - **Dependencies**: Task 8.6
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_props_execution.py -v -k "test_prop_7" --no-header`
    - **Estimated Complexity**: Low

  - [x] 8.17 Write unit tests for scheduler lifecycle, activation, and wake scheduling
    - Test empty `universe_strategies` → scheduler idles with INFO log
    - Test strategy with state `"disabled"` → skipped with WARNING
    - Test strategy name collision → activation refused with ERROR log
    - Test missing capital weight → activation refused with ERROR log
    - Test CapitalAllocator.validate_activation raises → skip strategy
    - Test successful activation → state transitions to "active", registered in ExecutionManager
    - Test daily wake time computation across DST boundary
    - Test weekly wake with configured day of week; weekend fallback to Monday
    - Test monthly wake on first trading day; February edge case
    - Test weekend skip (Saturday → Monday)
    - Test immediate rebalance when scheduler starts after wake but before deadline
    - Test skip when scheduler starts after deadline
    - Test double-wake prevention via order_audit check
    - Test sequential execution for coinciding wakes; skip if deadline exceeded
    - _Requirements: Req 1.1–1.11, 2.1–2.7_
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.6, 1.7, 1.8, 1.9, 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7
    - **Files Modified**: `tests/unit/execution/test_scheduler_lifecycle.py`
    - **Dependencies**: Task 8.1, Task 8.2
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_lifecycle.py -v --no-header`
    - **Estimated Complexity**: High

  - [x] 8.18 Write unit tests for data loading, signal generation, and bracket resolution
    - Test ParquetStore returns None → symbol excluded with WARNING
    - Test ParquetStore returns empty DataFrame → symbol excluded
    - Test inline refresh for ≤ stale_inline_refresh_max symbols
    - Test inline refresh disabled when stale_inline_refresh_max=0
    - Test min_fresh_data_pct threshold: below → abort, at threshold → proceed
    - Test all symbols excluded → rebalance aborted with ERROR + Telegram CRITICAL
    - Test synthetic bar construction with valid previous close and snapshot
    - Test synthetic bar skip when previous close is NaN/Inf/non-positive
    - Test min_warmup_bars check excludes symbols with insufficient data
    - Test generate_portfolio timeout → CRITICAL log, increment failure counter
    - Test generate_portfolio exception → CRITICAL log, increment failure counter
    - Test PortfolioTarget validation failure → ERROR log, increment failure counter
    - Test successful generate_portfolio → reset failure counter to 0
    - Test filter out-of-universe positions with WARNING per symbol
    - Test kill switch check before and after generate_portfolio
    - Test bracket policy resolution: config override > strategy property > "exempt"
    - Test ATR bracket computation for BUY (SL below, TP above) and SELL (SL above, TP below)
    - Test ATR insufficient data fallback to EXEMPT
    - _Requirements: Req 4.1–4.7, 5.1–5.6, 6.1–6.7, 17.1–17.7_
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 17.1, 17.2, 17.3, 17.4, 17.5, 17.6, 17.7
    - **Files Modified**: `tests/unit/execution/test_scheduler_data_signal.py`
    - **Dependencies**: Task 8.3, Task 8.4, Task 8.5
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_data_signal.py -v --no-header`
    - **Estimated Complexity**: High

  - [x] 8.19 Write unit tests for order submission, deadline guard, kill switch, and isolation
    - Test batch order submission with SELL before BUY ordering
    - Test DAY TIF on all submitted orders
    - Test deadline check before each order — abort remaining when exceeded
    - Test deadline check before snapshot phase — skip rebalance if past deadline
    - Test Gate 1 rejection (kill switch) → abort ALL remaining orders
    - Test other gate rejections → log WARNING, continue remaining
    - Test gateway connection failure → abort with CRITICAL + Telegram
    - Test audit write failure → abort with CRITICAL + Telegram
    - Test rebalance_id in all order_audit rows for the cycle
    - Test summary log: total attempted, accepted, rejected, notional
    - Test kill switch during various checkpoints → no further processing
    - Test strategy isolation at 3 consecutive failures
    - Test isolation_count reaching 3 → auto-disable
    - Test isolated strategy removed from schedule but positions retained in ledger
    - Test on_fill exception handling → WARNING log, fill processing continues
    - Test DAY-TIF expiry → order_audit updated to CANCELLED, next rebalance recomputes delta
    - Test partial fill → ledger reflects filled portion only
    - _Requirements: Req 8.1–8.10, 9.1–9.4, 12.1–12.5, 13.1–13.5, 14.1–14.4, 15.1–15.3_
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10, 9.1, 9.2, 9.3, 9.4, 12.1, 12.2, 12.3, 12.4, 12.5, 13.1, 13.2, 13.3, 13.4, 13.5, 14.1, 14.2, 14.3, 14.4, 15.1, 15.2, 15.3
    - **Files Modified**: `tests/unit/execution/test_scheduler_orders.py`
    - **Dependencies**: Task 8.6, Task 8.7, Task 8.4
    - **Testing Criteria**: `pytest tests/unit/execution/test_scheduler_orders.py -v --no-header`
    - **Estimated Complexity**: High

- [x] 9. Checkpoint — Verify Layers 3 & 4
  - Run: `pytest tests/unit/execution/test_eod_refresh.py tests/unit/execution/test_scheduler_lifecycle.py tests/unit/execution/test_scheduler_data_signal.py tests/unit/execution/test_scheduler_orders.py tests/unit/execution/test_scheduler_props_lifecycle.py tests/unit/execution/test_scheduler_props_data.py tests/unit/execution/test_scheduler_props_execution.py -v --tb=short && ruff check src/execution/universe_scheduler.py`
  - Ensure all tests pass, ask the user if questions arise.

- [x] 10. Layer 5 — Boot reconciliation integration and live.py wiring
  - [x] 10.1 Integrate universe strategy positions into boot reconciliation
    - Modify existing boot reconciliation in `src/execution/reconciliation.py` (or `src/execution/state.py` per Feature 4.6 implementation) to include universe strategy positions in the position verification formula: `sum(virtual_qty per symbol across ALL strategies) == physical_qty per symbol`
    - Ensure universe strategy positions are rehydrated from `live_state.sqlite` into `VirtualLedger` under the strategy's `name` key
    - Handle orphaned strategies: if a universe strategy is in `live_state.sqlite` but not in `config.execution.universe_strategies`, rehydrate positions, include in verification sum, log `[STRATEGY.EXEC] WARNING` indicating orphaned positions — do NOT auto-flatten, do NOT block reconciliation for other strategies
    - Handle expired DAY-TIF orders: `reqAllOpenOrders()` will not find them — existing downtime recovery logic updates local `order_audit` rows
    - _Requirements: Req 18.1, 18.2, 18.3, 18.4, 18.5_
    - **Requirement Trace**: Req 18.1, 18.2, 18.3, 18.4, 18.5
    - **Files Modified**: `src/execution/reconciliation.py` (or `src/execution/state.py`)
    - **Dependencies**: Task 8.1 (scheduler activation waits for reconciliation)
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py && pytest tests/unit/execution/test_reconciliation.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 10.2 Wire `UniverseRebalanceScheduler` and `EODRefreshTask` into `live.py` TaskGroup
    - With the TaskGroup now in place from Task 0.5, wire the universe components as additional peers within the TaskGroup
    - Import `UniverseRebalanceScheduler` and `EODRefreshTask` from `src/execution/universe_scheduler`
    - Create shared `rebalance_lock = asyncio.Lock()` passed to both
    - Instantiate scheduler with `LiveContext`, `ExecutionManager`, `StatePersistence`, `CapitalAllocator`, `ParquetStore`, gateway, `kill_switch_event`, notifier
    - Instantiate EOD task with `LiveContext`, gateway, `ParquetStore`, `kill_switch_event`, `rebalance_lock`
    - Add both as independent peers within the existing `asyncio.TaskGroup` alongside `StrategyDispatcher`
    - All three share the same `ExecutionManager`, `VirtualLedger`, `CapitalAllocator`, `kill_switch_event`
    - None imports from or directly references another
    - _Requirements: Req 1.4, 10.1 (TaskGroup hosting)_
    - **Requirement Trace**: Req 1.4, 10.1
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 0.5 (TaskGroup exists in live.py), Task 8.7 (scheduler run() exists), Task 7.2 (EOD run() exists), Task 10.1 (reconciliation handles universe positions)
    - **Testing Criteria**: `ruff check live.py && pytest tests/unit/gateway/test_live_entry.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 10.3 Write unit tests for boot reconciliation with universe positions
    - Test universe strategy positions included in verification sum alongside single-symbol positions
    - Test orphaned strategy positions (removed from config): rehydrated, included in sum, WARNING logged
    - Test orphaned positions do NOT block reconciliation
    - Test expired DAY-TIF orders not found in reqAllOpenOrders — graceful handling
    - Test scheduler does not activate until reconciliation passes
    - _Requirements: Req 18.1, 18.2, 18.3, 18.4, 18.5_
    - **Requirement Trace**: Req 18.1, 18.2, 18.3, 18.4, 18.5
    - **Files Modified**: `tests/unit/execution/test_reconciliation_universe.py`
    - **Dependencies**: Task 10.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_universe.py -v --no-header`
    - **Estimated Complexity**: Medium

  - [x] 10.4 Write property test for Property 17: Orphaned position rehydration
    - **Property 17: Orphaned position rehydration**
    - Generate random strategies with/without config presence and random positions in live_state.sqlite; verify: all orphaned positions rehydrated, included in verification sum, WARNING logged, positions NOT auto-flattened
    - Additionally verify that boot reconciliation returns a passing result (no CRITICAL error, no halt) when orphaned positions are present, and that other configured universe strategies proceed to activation normally despite the orphaned strategy's positions remaining in the ledger
    - Minimum 100 iterations
    - **Validates: Requirements 18.5**
    - **Files Modified**: `tests/unit/execution/test_reconciliation_universe_props.py`
    - **Dependencies**: Task 10.1
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_universe_props.py -v --no-header`
    - **Estimated Complexity**: Medium

- [x] 11. Layer 6 — CLI extensions (depends on Layer 0 config only)
  - [x] 11.1 Implement `_resolve_universe_symbols()` helper and `--universe` argument on download and update commands
    - Add `_resolve_universe_symbols(universe_arg: str, config: SystemConfig) -> list[str]` to `src/cli/research/commands.py`
    - When `universe_arg` is a strategy name: load class via `load_strategy_class()` with `BaseUniverseStrategy` filtering, instantiate, read `universe_symbols`; exit code 1 if not found
    - When `universe_arg == "all"`: resolve all classes from `config.execution.universe_strategies`, collect union of symbols (deduplicated); exit code 0 with INFO if config list empty
    - Log INFO: "Resolved {N} symbols from universe strategy '{name}'" or "Resolved {N} unique symbols from {M} universe strategies"
    - Add `--universe` argument to `_cmd_download()` and `_cmd_update()`, mutually exclusive with `--symbols`
    - Default `--bar-size` to `"1 day"` when `--universe` specified and `--bar-size` not explicitly set
    - Pass resolved symbol list to existing `StandaloneDownloadService.run_batch()` pipeline
    - _Requirements: Req 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7, 19.8_
    - **Requirement Trace**: Req 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7, 19.8
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Task 1.1 (config with universe_strategies)
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Medium

  - [x] 11.2 Write unit tests for CLI universe resolution
    - Test `--universe <name>` resolves strategy symbols correctly
    - Test `--universe all` deduplicates symbols across multiple universes
    - Test `--universe all` with empty config → exit 0 with INFO
    - Test `--universe <name>` with non-existent strategy → exit 1
    - Test `--universe` mutually exclusive with `--symbols`
    - Test default bar_size="1 day" when --universe specified
    - Test log messages for resolved symbol counts
    - _Requirements: Req 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7, 19.8_
    - **Requirement Trace**: Req 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7, 19.8
    - **Files Modified**: `tests/unit/cli/test_universe_download.py`
    - **Dependencies**: Task 11.1
    - **Testing Criteria**: `pytest tests/unit/cli/test_universe_download.py -v --no-header`
    - **Estimated Complexity**: Medium

- [x] 12. Layer 7 — Package exports and final verification
  - [x] 12.1 Update `src/execution/__init__.py` and `universe_scheduler.py` `__all__`
    - Add `UniverseRebalanceScheduler` and `EODRefreshTask` to `src/execution/__init__.py` `__all__` list (maintain alphabetical order) with corresponding imports from `src.execution.universe_scheduler`
    - Ensure `universe_scheduler.py` module-level `__all__` lists all public names: `UniverseRebalanceScheduler`, `EODRefreshTask`
    - Verify no imports from `src/backtest/` anywhere in `universe_scheduler.py`
    - Verify imports follow permitted dependency DAG: `src/core/`, `src/strategy/`, `src/data/`, `src/gateway/`, `src/notifications/`
    - _Requirements: Req 20.1, 20.2, 20.3, 20.4, 20.5_
    - **Requirement Trace**: Req 20.1, 20.2, 20.3, 20.4, 20.5
    - **Files Modified**: `src/execution/__init__.py`, `src/execution/universe_scheduler.py`
    - **Dependencies**: Task 8.7 (all scheduler code complete)
    - **Testing Criteria**: `ruff check src/execution/__init__.py src/execution/universe_scheduler.py && python -c "from src.execution import UniverseRebalanceScheduler, EODRefreshTask; print('OK')"`
    - **Estimated Complexity**: Low

  - [x] 12.2 Full test suite run and coverage verification gate
    - Run the complete test suite to verify zero regressions across the entire project
    - Run coverage for the critical path module: `pytest tests/unit/execution/ --cov=src/execution/universe_scheduler --cov-report=term-missing -v`
    - Target: 100% line coverage on `src/execution/universe_scheduler.py` per tech_constraints.md §5 (live order path critical path)
    - Verify all existing tests in `tests/unit/execution/test_risk.py`, `tests/unit/execution/test_execution.py`, `tests/unit/strategy/test_base_universe.py`, `tests/unit/gateway/test_live_entry.py` still pass (zero regressions from Layer 1 and Layer 5 modifications)
    - _Requirements: NFR-4 (test coverage)_
    - **Requirement Trace**: NFR-4
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks
    - **Testing Criteria**: `pytest tests/ -v --tb=short && pytest tests/unit/execution/ --cov=src/execution/universe_scheduler --cov-fail-under=100`
    - **Estimated Complexity**: Low

- [x] 13. Final checkpoint — Complete feature verification
  - Run: `pytest tests/ -v --tb=short && ruff check . && ruff format --check .`
  - Verify zero test failures, zero lint violations, zero format issues.
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation at each layer boundary
- Property tests validate universal correctness properties from the design document (18 properties total)
- Unit tests validate specific examples, edge cases, and error handling paths
- All IBKR interactions (snapshots, historical data, order submission) are tested via mocks — no live TWS connection required for any task
- The `src/execution/universe_scheduler.py` module contains all new classes (`UniverseRebalanceScheduler`, `EODRefreshTask`, `_SnapshotCollector`, `_DeltaComputationEngine`, internal dataclasses) — tasks writing to this file must execute sequentially
- Layer 1 modifications (Tasks 3.1-3.3) are backward-compatible — all new parameters have default values, existing call sites are unaffected
- Layer 6 (CLI) depends only on Layer 0 config and can be developed in parallel with Layers 2-5

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["0.1", "0.3"] },
    { "id": 1, "tasks": ["0.2", "0.4"] },
    { "id": 2, "tasks": ["0.5"] },
    { "id": 3, "tasks": ["0.6"] },
    { "id": 4, "tasks": ["0.7"] },
    { "id": 5, "tasks": ["0.8"] },
    { "id": 6, "tasks": ["1.1", "1.2"] },
    { "id": 7, "tasks": ["3.1", "3.2", "3.3", "11.1"] },
    { "id": 8, "tasks": ["1.3", "5.1"] },
    { "id": 9, "tasks": ["1.4", "3.4", "5.2"] },
    { "id": 10, "tasks": ["3.5", "5.3", "5.4"] },
    { "id": 11, "tasks": ["5.5", "5.6", "5.11", "7.1"] },
    { "id": 12, "tasks": ["5.7", "5.10", "7.2", "11.2"] },
    { "id": 13, "tasks": ["5.8", "7.3", "8.1"] },
    { "id": 14, "tasks": ["5.9", "8.2", "8.8"] },
    { "id": 15, "tasks": ["8.3", "8.9", "10.1"] },
    { "id": 16, "tasks": ["8.4", "8.10", "10.3", "10.4"] },
    { "id": 17, "tasks": ["8.5", "8.11", "8.13"] },
    { "id": 18, "tasks": ["8.6", "8.12", "8.14"] },
    { "id": 19, "tasks": ["8.7", "8.16"] },
    { "id": 20, "tasks": ["8.15", "8.17", "8.18", "8.19", "10.2"] },
    { "id": 21, "tasks": ["12.1", "12.2"] }
  ]
}
```
