# Implementation Plan: Strategy Dispatcher & Computation Budget (Feature 5.1)

## Overview

Layered implementation of the `StrategyDispatcher` — the central orchestration class for live strategy execution — and its supporting classes `ComputationBudgetEnforcer` and `_HistoricalBarFetcher`. Layer 0 is a pre-task layer that modifies existing modules: adds `register_strategy()` / `deregister_strategy()` encapsulation methods to `ExecutionManager` in `src/execution/execution.py` (Decision T3), adds 4 new fields (`dispatch_mode`, `strategy_dispatch_modes`, `strategies`, `mode_b_mtm_snapshots`) with validators to `ExecutionConfig` in `src/core/config.py`, and adds a `dispatch_mode TEXT` column migration to `StatePersistence` in `src/execution/state.py`. Layer 1 builds `ComputationBudgetEnforcer` as an independent leaf class with `__init__()`, `check()`, `reset()`, `consecutive_violations` property, and `hard_kill_timeout_seconds` property — the dual timing escalation state machine. Layer 2 builds `_HistoricalBarFetcher` as an independent leaf class with `fetch_bars()`, `fetch_snapshot_price()`, and `fold_bars()` static method for Mode B bar collection, snapshot pricing, and deterministic OHLCV aggregation. Layer 3 builds the `_ActiveStrategy` dataclass and all pure helper functions: `_check_signal_freshness()`, `_check_no_fly_zone()`, `_is_trading_day()`, `_compute_next_bar_boundary()`, `_resolve_dispatch_mode()` — each testable in isolation with no dispatcher dependency. Layer 4 builds the core dispatch path `_dispatch_bar()`: warmup gating → budget enforcement → `generate_signals()` wrapping with scoped `except Exception` → `SignalOutput` validation → freshness check → no-fly zone check → kill switch guard → `ExecutionManager.submit_signal()`. Layer 5 builds strategy activation/deactivation lifecycle: `_activate_strategies()`, `_activate_single_strategy()`, `_deactivate_strategy()` with name-based discovery, VG-02 validation, duplicate name check, capital weight validation, DB state reconciliation, EM register/deregister, and FeedManager subscribe/unsubscribe. Layer 6 builds the isolation protocol: `_isolate_strategy()` with the 6-step atomic sequence (best-effort completion) and `_cancel_strategy_orders()` querying audit DB + `gateway.cancel_order()`. Layer 7 builds the Mode A dispatch loop: `_dispatch_mode_a_loop()` consuming bars from per-strategy `asyncio.Queue`, integrating stale feed checks, and feeding into `_dispatch_bar()`. Layer 8 builds Mode B dispatch loops: `_dispatch_mode_b_loop()` for intraday polling with bar boundary alignment and schema validation, `_dispatch_daily_loop()` for scheduled-wake with weekend skip and early close handling, `_initial_warmup_fill()` for initial bar fetch, and Mode B pacing feasibility check. Layer 9 wires the `StrategyDispatcher` orchestration class: `__init__()`, `run()`, `_wait_for_operational()`, TaskGroup creation, strategy activation, shutdown/kill switch awaiting, and cleanup. Layer 10 updates package exports and verifies import-linter contracts. Layer 11 runs the full property-based integration test suite and final verification. Property-based tests (Hypothesis) validate all 20 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Pre-task: ExecutionManager encapsulation, config extensions, state migration
  - [x] 1.1 Add `register_strategy()` and `deregister_strategy()` to `ExecutionManager` in `src/execution/execution.py`
    - Add `register_strategy(self, name: str, instance: Any) -> None` that assigns `self._strategy_registry[name] = instance` and logs `[ORDER.MGMT] INFO` with the strategy name.
    - Add `deregister_strategy(self, name: str) -> None` that calls `self._strategy_registry.pop(name, None)` and logs `[ORDER.MGMT] INFO` if a strategy was removed. No-op if name not registered.
    - Both methods encapsulate direct dict mutation on `_strategy_registry` per Decision T3 in design.md.
    - Do NOT change any existing `_strategy_registry` usage — these are additive methods only.
    - _Requirements: 12.1, 12.2, 12.4_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: None (extends existing class)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add dispatch mode fields and validators to `ExecutionConfig` in `src/core/config.py`
    - Add `dispatch_mode: Literal["tick", "historical_wake"] = "tick"` to `ExecutionConfig`.
    - Add `strategy_dispatch_modes: dict[str, str] = Field(default_factory=dict)` to `ExecutionConfig`.
    - Add `strategies: list[str] = Field(default_factory=list)` to `ExecutionConfig`.
    - Add `mode_b_mtm_snapshots: bool = True` to `ExecutionConfig`.
    - Add `@model_validator(mode="after")` method `_validate_dispatch_modes` that iterates `strategy_dispatch_modes` values and raises `ValueError` if any value is not `"tick"` or `"historical_wake"`.
    - Add `@model_validator(mode="after")` method `_warn_orphan_dispatch_overrides` that collects keys in `strategy_dispatch_modes` not present in `strategies` and stores as `_orphan_dispatch_keys` frozenset via `object.__setattr__()` (frozen model).
    - _Requirements: 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 15.7_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf config model)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Add `dispatch_mode TEXT` column migration to `StatePersistence` in `src/execution/state.py`
    - Add a new idempotent migration method `_migrate_dispatch_mode(self) -> None` that executes `ALTER TABLE strategy_state ADD COLUMN dispatch_mode TEXT` wrapped in a try/except for `sqlite3.OperationalError` (column already exists → no-op).
    - Call `_migrate_dispatch_mode()` from `__aenter__()` after existing migrations (`_migrate_session_state`, `_migrate_close_reason_column`) and before `_upsert_session_state()`.
    - Add a public method `update_dispatch_mode(self, strategy_name: str, dispatch_mode: str) -> None` that executes `UPDATE strategy_state SET dispatch_mode = ? WHERE strategy_name = ?`. Log `[ORDER.MGMT] INFO` on success.
    - _Requirements: 16.1, 16.2, 16.3_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (extends existing class)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x]* 1.4 Write unit tests for `register_strategy()` and `deregister_strategy()`
    - Test `register_strategy("my_sma", mock_instance)` adds entry to `_strategy_registry`. Verify via `em._strategy_registry["my_sma"] is mock_instance`.
    - Test `register_strategy()` overwrites existing entry if called twice with same name.
    - Test `deregister_strategy("my_sma")` removes entry from `_strategy_registry`. Verify key absent.
    - Test `deregister_strategy("nonexistent")` is a no-op — no error raised.
    - Test INFO log emitted on register and deregister.
    - _Requirements: 12.1, 12.2, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_execution.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution.py -v -k "register_strategy or deregister_strategy"`
    - **Estimated Complexity**: Low

  - [x]* 1.5 Write unit tests for `ExecutionConfig` dispatch mode fields and validators
    - Test default values: `dispatch_mode="tick"`, `strategy_dispatch_modes={}`, `strategies=[]`, `mode_b_mtm_snapshots=True`.
    - Test `dispatch_mode="historical_wake"` accepted.
    - Test `dispatch_mode="invalid"` raises `ValidationError`.
    - Test `strategy_dispatch_modes={"my_sma": "tick", "my_rsi": "historical_wake"}` accepted.
    - Test `strategy_dispatch_modes={"my_sma": "bad_mode"}` raises `ValidationError`.
    - Test orphan detection: `strategies=["a"]`, `strategy_dispatch_modes={"b": "tick"}` — verify `_orphan_dispatch_keys == frozenset({"b"})`.
    - Test no orphans: `strategies=["a"]`, `strategy_dispatch_modes={"a": "tick"}` — verify `_orphan_dispatch_keys == frozenset()`.
    - Test `strategies=["my_sma", "my_rsi"]` accepted as list of strings.
    - _Requirements: 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 15.7, NFR-4_
    - **Files Modified**: `tests/unit/core/test_config.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py -v -k "dispatch_mode or strategy_dispatch_modes or mode_b_mtm"`
    - **Estimated Complexity**: Low

  - [x]* 1.6 Write unit tests for `dispatch_mode` column migration and `update_dispatch_mode()`
    - Test migration adds `dispatch_mode` column to `strategy_state` table. Verify via `PRAGMA table_info(strategy_state)`.
    - Test migration idempotence: call `_migrate_dispatch_mode()` twice — no error, no schema change.
    - Test existing `strategy_state` rows have `dispatch_mode = NULL` after migration.
    - Test `update_dispatch_mode("my_sma", "tick")` writes the value. Verify via `SELECT dispatch_mode FROM strategy_state WHERE strategy_name = 'my_sma'`.
    - Test backward compatibility: existing `StatePersistence` tests still pass with the new column present.
    - _Requirements: 16.1, 16.2, 16.3, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "dispatch_mode_migration or update_dispatch_mode"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/execution/execution.py src/core/config.py src/execution/state.py` (zero violations), `pytest tests/unit/core/ tests/unit/execution/ -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — ComputationBudgetEnforcer (independent leaf class)
  - [x] 3.1 Implement `ComputationBudgetEnforcer` in `src/execution/dispatcher.py`
    - Create `src/execution/dispatcher.py` with module docstring, imports (`time`, `logging`, `asyncio`, `dataclasses`, `collections`, `datetime`, `pathlib`, `zoneinfo`).
    - Add module-level `logger = logging.getLogger(__name__)` and `_STRATEGY_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}` and `_DATA_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}`.
    - Implement `ComputationBudgetEnforcer.__init__(self, budget_ms: int, hard_kill_multiplier: float = 2.0, warn_threshold: int = 1, disable_threshold: int = 3) -> None`:
      - Store all parameters. Initialize `self._consecutive_violations: int = 0`.
    - Implement `consecutive_violations` property returning `self._consecutive_violations`.
    - Implement `hard_kill_timeout_seconds` property returning `self._budget_ms * self._hard_kill_multiplier / 1000.0`.
    - Implement `check(self, elapsed_ns: int) -> str`:
      - Compute `elapsed_ms = elapsed_ns / 1_000_000`.
      - If `elapsed_ms <= self._budget_ms`: reset `self._consecutive_violations = 0`, return `"ok"`.
      - Else: increment `self._consecutive_violations`.
      - If `self._consecutive_violations >= self._disable_threshold`: return `"disable"`.
      - If `self._consecutive_violations >= self._warn_threshold`: return `"warn_skip"`.
      - Otherwise return `"warn_skip"` (default threshold is 1, so any violation triggers skip).
    - Implement `reset(self) -> None`: set `self._consecutive_violations = 0`.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: None (independent leaf class)
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Low

  - [x]* 3.2 Write unit tests for `ComputationBudgetEnforcer`
    - Test `check()` with elapsed_ns within budget returns `"ok"` and resets counter to 0.
    - Test `check()` with elapsed_ns exceeding budget returns `"warn_skip"` and increments counter.
    - Test `check()` after 3 consecutive violations returns `"disable"` (default `disable_threshold=3`).
    - Test counter resets on within-budget call: exceed twice, then within-budget, then exceed once → counter is 1, not 3.
    - Test `reset()` zeros the counter: exceed twice, call `reset()`, exceed once → counter is 1.
    - Test `hard_kill_timeout_seconds` returns `budget_ms * 2.0 / 1000.0` with default multiplier.
    - Test custom thresholds: `warn_threshold=2, disable_threshold=5` — first violation returns `"warn_skip"` only after 2nd violation.
    - Test exact boundary: `elapsed_ms == budget_ms` returns `"ok"` (within budget, not exceeded).
    - Test `consecutive_violations` property reflects current counter value.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "budget_enforcer"`
    - **Estimated Complexity**: Low

  - [x]* 3.3 Write property test for budget escalation state machine (Property 3)
    - **Property 3: Budget Escalation State Machine** — for any sequence of `generate_signals()` invocations, if `k` consecutive invocations exceed the budget and the preceding invocation was within budget, then: (a) after each over-budget invocation where counter >= `warn_threshold`, the result is `"warn_skip"`; (b) when counter reaches `disable_threshold`, the result is `"disable"`; (c) any within-budget invocation resets the counter to zero.
    - Use Hypothesis to generate random sequences of (elapsed_ns, budget_ms) pairs. Replay sequences through `check()`. Verify counter transitions match the state machine exactly.
    - Tag: `# Feature: strategy-dispatcher-computation-budget, Property 3: Budget Escalation State Machine`
    - **Validates: Requirements 3.4, 3.5, 3.6, 3.7**
    - _Requirements: 3.4, 3.5, 3.6, 3.7_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write property test for hard timeout is terminal (Property 18)
    - **Property 18: Hard Timeout Kill is Terminal** — for any strategy, if `asyncio.wait_for()` raises `TimeoutError`, the strategy SHALL be immediately disabled. The escalation counter SHALL NOT be evaluated.
    - Use Hypothesis to generate arbitrary counter states. Verify that hard timeout always results in immediate disable regardless of counter value.
    - Tag: `# Feature: strategy-dispatcher-computation-budget, Property 18: Hard Timeout Kill is Terminal`
    - **Validates: Requirements 3.8**
    - _Requirements: 3.8_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_18"`
    - **Estimated Complexity**: Low

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 5. Layer 2 — _HistoricalBarFetcher (independent leaf class)
  - [x] 5.1 Implement `_HistoricalBarFetcher` in `src/execution/dispatcher.py`
    - Implement `_HistoricalBarFetcher.__init__(self, gateway: Any, request_id_dispenser: Any, consumer_queue: asyncio.Queue[dict[str, Any]]) -> None`: store refs, no I/O.
    - When the dispatcher registers its consumer queue with the gateway via `register_consumer()`, it SHALL specify `event_types=frozenset({"historical_data", "historical_data_end", "tick_price"})` to filter only the event types Mode B needs.
    - Implement `async def fetch_bars(self, contract, bar_size_setting, duration_str, end_date_time="", use_rth=1, timeout_seconds=60.0) -> list[dict[str, Any]]`:
      - Allocate `req_id` from dispenser.
      - Call `gateway.request_historical_data(req_id, contract, end_date_time, duration_str, bar_size_setting, "TRADES", use_rth, 2, False)`.
      - Collect events from `consumer_queue` filtering by `req_id`. Accumulate `historical_data` events, return on `historical_data_end`.
      - Convert bar timestamps to UTC-aware `datetime`. Set `synthetic=False` for all historical bars.
      - Raise `asyncio.TimeoutError` if no `historical_data_end` within `timeout_seconds`.
      - Enforce 11s pacing (`_PACING_SECONDS = 11.0`) via `await asyncio.sleep(11.0)` after each call.
    - Implement `async def fetch_snapshot_price(self, contract, timeout_seconds=10.0) -> float | None`:
      - Allocate `req_id`, call `gateway.request_market_data(req_id, contract, "", snapshot=True, regulatory_snapshot=False)`.
      - Listen for `tick_price` event with `tickType == 4` (LAST). Return price or `None` on timeout.
    - Implement `@staticmethod def fold_bars(constituents: list[dict[str, Any]]) -> dict[str, Any]`:
      - `open = constituents[0]["open"]`, `high = max(all highs)`, `low = min(all lows)`, `close = constituents[-1]["close"]`, `volume = sum(all volumes)`, `timestamp = constituents[0]["timestamp"]`, `synthetic = all(b.get("synthetic", False) for b in constituents)`.
    - _Requirements: 7.1, 7.3, 7.5, 7.6, 7.7, 13.1, 13.2, 13.3, 13.4_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 3.1 must be complete (file exists)
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.2 Write unit tests for `_HistoricalBarFetcher`
    - Test `fetch_bars()` collects bars from mock gateway events and returns list of bar dicts with correct schema.
    - Test `fetch_bars()` raises `asyncio.TimeoutError` when no `historical_data_end` arrives.
    - Test `fetch_bars()` enforces 11s pacing: mock `asyncio.sleep` and verify it is called with `11.0`.
    - Test `fetch_bars()` filters events by `req_id` — ignores events for other requests.
    - Test `fetch_bars()` bar timestamp conversion to UTC-aware datetime.
    - Test `fetch_bars()` sets `synthetic=False` on all returned bars.
    - Test `fetch_snapshot_price()` returns LAST tick price from mock gateway event.
    - Test `fetch_snapshot_price()` returns `None` on timeout.
    - Test `fold_bars()` with single bar: output == input fields.
    - Test `fold_bars()` with multiple bars: correct open/high/low/close/volume/timestamp aggregation.
    - Test `fold_bars()` synthetic flag: all synthetic → True, any non-synthetic → False.
    - _Requirements: 7.1, 7.3, 7.5, 7.6, 7.7, 13.1, 13.2, 13.3, 13.4, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "historical_bar_fetcher or fold_bars"`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write property test for OHLCV fold determinism (Property 10)
    - **Property 10: OHLCV Fold Determinism** — for any list of N constituent bar dicts (N >= 1), `fold_bars()` SHALL produce: `open == constituents[0]["open"]`, `high == max(all highs)`, `low == min(all lows)`, `close == constituents[-1]["close"]`, `volume == sum(all volumes)`, `timestamp == constituents[0]["timestamp"]`.
    - Use Hypothesis to generate lists of 1-50 bar dicts with random OHLCV float values. Verify fold output matches the arithmetic invariants exactly.
    - Tag: `# Feature: strategy-dispatcher-computation-budget, Property 10: OHLCV Fold Determinism`
    - **Validates: Requirements 7.6**
    - _Requirements: 7.6_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_10"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 7. Layer 3 — _ActiveStrategy dataclass and signal filtering helpers
  - [x] 7.1 Implement `_ActiveStrategy` dataclass and constant maps in `src/execution/dispatcher.py`
    - Implement `_ActiveStrategy` as a mutable `@dataclasses.dataclass(frozen=False)` with fields: `name: str`, `instance: BaseStrategy`, `contract: Any`, `timeframe: str`, `min_warmup_bars: int`, `dispatch_mode: str`, `task: asyncio.Task[None] | None = None`, `consumer_queue: asyncio.Queue[dict[str, Any]] | None = None`, `budget_enforcer: ComputationBudgetEnforcer | None = None`, `bars_delivered: int = 0`, `data_exception_counter: int = 0`, `has_waked_today: bool = False`, `rolling_window: collections.deque | None = None`, `con_id: int = 0`.
    - Add module-level constant `_FRESHNESS_WINDOWS: dict[str, timedelta | None]` with values: `"1 min" → 15s`, `"5 mins" → 30s`, `"15 mins" → 90s`, `"1 hour" → 5min`, `"4 hours" → 10min`, `"1 day" → None`.
    - Add module-level constant `_WARMUP_DURATION_MAP: dict[str, str]` mapping timeframes to `durationStr` values for initial warmup fetch.
    - _Requirements: 5.7, 10.2_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 5.1 must be complete (file exists)
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Low

  - [x] 7.2 Implement signal filtering and dispatch mode helper functions in `src/execution/dispatcher.py`
    - Implement `_check_signal_freshness(bar_close_time: datetime, signal_time: datetime, timeframe: str) -> bool`:
      - Look up freshness window from `_FRESHNESS_WINDOWS`. Daily → always return `True`.
      - Compute `elapsed = signal_time - bar_close_time`. Return `True` if within window, `False` if expired.
    - Implement `_check_no_fly_zone(timeframe: str, now_utc: datetime) -> bool`:
      - Convert 15:55–16:00 US/Eastern to UTC using `zoneinfo.ZoneInfo("US/Eastern")`.
      - Daily strategies exempt — always return `True`.
      - Return `True` if submission allowed, `False` if blocked.
    - Implement `_is_trading_day(date: datetime) -> bool`:
      - Return `False` for Saturday/Sunday (weekday 5, 6). `True` for all weekdays.
      - Holiday detection deferred.
    - Implement `_compute_next_bar_boundary(timeframe: str, now_utc: datetime) -> datetime`:
      - Use `BAR_PERIOD_SECONDS[timeframe]` to compute the next bar boundary aligned to the period.
      - For 5-min bars: minute is a multiple of 5, seconds and microseconds are zero.
      - Return a UTC-aware datetime strictly in the future relative to `now_utc`.
    - Implement `_resolve_dispatch_mode(strategy_name: str, timeframe: str, config_execution: Any) -> str`:
      - Priority: per-strategy override from `config_execution.strategy_dispatch_modes[strategy_name]` if present → else `"historical_wake"` if `timeframe == "1 day"` → else `config_execution.dispatch_mode`.
    - _Requirements: 8.1, 8.8, 9.1, 9.2, 9.3, 10.1, 10.2, 10.3, 11.1, 11.2, 11.4_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Medium

  - [x]* 7.3 Write unit tests for signal filtering helpers
    - Test `_check_signal_freshness()` returns `True` for signal within 5-min window (30s).
    - Test `_check_signal_freshness()` returns `False` for signal exceeding 5-min window (31s).
    - Test `_check_signal_freshness()` daily timeframe always returns `True`.
    - Test `_check_signal_freshness()` exact boundary: elapsed == window → still fresh (True).
    - Test `_check_no_fly_zone()` returns `False` for 15:56 ET with `"5 mins"` timeframe.
    - Test `_check_no_fly_zone()` returns `True` for 15:54 ET with `"5 mins"` timeframe.
    - Test `_check_no_fly_zone()` daily exempt: returns `True` for 15:56 ET with `"1 day"` timeframe.
    - Test `_is_trading_day()` returns `True` for Monday-Friday.
    - Test `_is_trading_day()` returns `False` for Saturday and Sunday.
    - Test `_compute_next_bar_boundary()` for 5-min bars aligns to 5-min intervals.
    - Test `_compute_next_bar_boundary()` returns strictly future timestamp.
    - Test `_compute_next_bar_boundary()` for 1-hour bars aligns to hour boundaries.
    - Test `_resolve_dispatch_mode()` per-strategy override takes precedence.
    - Test `_resolve_dispatch_mode()` daily auto-fallback to `"historical_wake"`.
    - Test `_resolve_dispatch_mode()` falls back to global default when no override and non-daily.
    - _Requirements: 8.1, 8.8, 9.1, 9.2, 9.3, 10.1, 10.2, 10.3, 11.1, 11.2, 11.4, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Tasks 7.1, 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "freshness or no_fly or trading_day or bar_boundary or resolve_dispatch_mode"`
    - **Estimated Complexity**: Medium

  - [x]* 7.4 Write property tests for signal filtering and dispatch mode (Properties 5, 11, 13, 14, 20)
    - **Property 5: Signal Freshness and No-Fly Zone Filtering** — for any non-flat signal, if elapsed exceeds the timeframe's freshness window the signal is discarded. Daily exempt from both checks.
    - **Property 11: Mode B Bar Boundary Alignment** — for any intraday timeframe and any UTC timestamp during RTH, `_compute_next_bar_boundary()` returns a timestamp aligned to the bar period and strictly in the future.
    - **Property 13: Dispatch Mode Resolution Priority** — for any strategy name and timeframe, the effective mode follows the priority: per-strategy override > daily auto-fallback > global default.
    - **Property 14: Daily Strategy Single-Wake Per Trading Day** — for any daily strategy, weekend days are skipped. (Validated via `_is_trading_day()` returning False for Sat/Sun.)
    - **Property 20: Config Validation — Invalid Dispatch Mode Rejection** — for any invalid dispatch mode string, `ExecutionConfig` raises `ValidationError`.
    - Use Hypothesis to generate random timestamps, timeframe strings, and config values. Verify invariants hold.
    - Tag each: `# Feature: strategy-dispatcher-computation-budget, Property N: Title`
    - **Validates: Requirements 10.1, 10.2, 10.3, 11.1, 11.4, 8.6, 8.8, 9.3, 15.5, 15.6**
    - _Requirements: 10.1, 10.2, 10.3, 11.1, 11.4, 8.6, 8.8, 9.3, 15.5, 15.6_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Tasks 7.1, 7.2, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_5 or property_11 or property_13 or property_14 or property_20"`
    - **Estimated Complexity**: Medium

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 9. Layer 4 — Core dispatch logic: `_dispatch_bar()`
  - [x] 9.1 Implement `_dispatch_bar()` as a method on `StrategyDispatcher` (class skeleton) in `src/execution/dispatcher.py`
    - Create the `StrategyDispatcher` class skeleton with `__init__()` accepting `context: LiveContext`, `feed_manager: Any`, `execution_manager: Any`, `state_persistence: Any`, `gateway: Any`, `kill_switch_event: asyncio.Event`, `notifier: Any | None = None`. Store all as instance attributes. Initialize `self._active_strategies: dict[str, _ActiveStrategy] = {}`.
    - Register a dedicated consumer queue with the gateway: `self._gateway.register_consumer("dispatcher", self._gateway_queue, event_types=frozenset({"historical_data", "historical_data_end", "tick_price"}))`. This queue is shared across all Mode B strategies for collecting historical and snapshot events.
    - Implement `async def _dispatch_bar(self, active: _ActiveStrategy, bar_close_time: datetime, df: pd.DataFrame, last_price: float | None) -> None`:
      - Step 1: Check `active` strategy state is `"active"` via `self._state_persistence.get_state(active.name)`. If not active → return.
      - Step 2: Check `self._kill_switch_event.is_set()` → return if set.
      - Step 3: Warmup gating: if `active.bars_delivered < active.min_warmup_bars` → increment `bars_delivered`, return.
      - Step 4: Wrap `active.instance.generate_signals(df)` in `asyncio.wait_for(timeout=active.budget_enforcer.hard_kill_timeout_seconds)`.
      - Step 5: Measure elapsed via `time.perf_counter_ns()`.
      - Step 6: On `asyncio.TimeoutError` → log CRITICAL, call `_isolate_strategy(active, "hard_timeout_kill")`, return.
      - Step 7: On `Exception` (scoped — isolation boundary) → log CRITICAL with traceback, call `_isolate_strategy(active, "unhandled_signal_exception")`, return.
      - Step 8: Feed elapsed to `active.budget_enforcer.check(elapsed_ns)`.
      - Step 9: If `"disable"` → call `_isolate_strategy(active, "consecutive_budget_violations")`, return.
      - Step 10: If `"warn_skip"` → log WARNING, discard signal, return.
      - Step 11: Validate return via `SignalOutput.model_validate(result)`. On `ValidationError` → log ERROR, return (no isolation).
      - Step 12: If validated `signal.signal == 0` → no-op, return.
      - Step 13: Check kill switch again (race condition guard) → return if set.
      - Step 14: Check signal freshness via `_check_signal_freshness()` → discard if stale.
      - Step 15: Check no-fly zone via `_check_no_fly_zone()` → block if in zone (daily exempt).
      - Step 16: Submit to `self._execution_manager.submit_signal()`.
    - Increment `active.bars_delivered` after successful bar processing.
    - Reset `active.data_exception_counter = 0` on successful dispatch.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 3.1, 3.2, 3.6, 3.7, 3.8, 4.3, 10.1, 10.3, 10.4, 11.1, 14.1, 14.2, 14.4_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Tasks 3.1, 7.1, 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: High

  - [x]* 9.2 Write unit tests for `_dispatch_bar()`
    - Test warmup gating: bars_delivered < min_warmup_bars → `generate_signals()` not called.
    - Test warmup passes: bars_delivered >= min_warmup_bars → `generate_signals()` called.
    - Test budget within → signal submitted to EM.
    - Test budget exceeded (warn_skip) → signal discarded, WARNING logged.
    - Test budget exceeded (disable) → `_isolate_strategy()` called.
    - Test `generate_signals()` raises Exception → CRITICAL logged, isolation triggered.
    - Test `asyncio.wait_for` TimeoutError → immediate disable, CRITICAL logged.
    - Test `SignalOutput` validation failure → ERROR logged, no isolation.
    - Test `signal == 0` → no submission to EM.
    - Test freshness expired → signal discarded, WARNING logged.
    - Test no-fly zone active → signal blocked, INFO logged.
    - Test daily strategy exempt from no-fly zone.
    - Test kill switch set before dispatch → `generate_signals()` not called.
    - Test kill switch set after `generate_signals()` but before submit → signal not submitted.
    - Test successful submission path: all checks pass → `submit_signal()` called with correct args.
    - Test `data_exception_counter` resets to 0 on successful dispatch.
    - Mock all dependencies: gateway, feed_manager, execution_manager, state_persistence.
    - _Requirements: 2.1, 2.3, 2.5, 2.6, 2.8, 3.6, 3.7, 3.8, 10.1, 10.3, 11.1, 14.1, 14.2, 14.4, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "dispatch_bar"`
    - **Estimated Complexity**: High

  - [x]* 9.3 Write property tests for dispatch gating, signal validation routing, and kill switch (Properties 2, 4, 6)
    - **Property 2: Dispatch Gating — State and Warmup** — for any strategy not in `"active"` state and any strategy with `bars_delivered < min_warmup_bars`, the dispatcher SHALL NOT invoke `generate_signals()`.
    - **Property 4: Signal Validation Routes Correctly Without Isolation** — if validation fails, signal is discarded but no isolation. If signal == 0, no submission. If signal != 0 and valid, submitted.
    - **Property 6: Kill Switch Halts All Signal Processing** — when `kill_switch_event.is_set()`, no `generate_signals()` invocations and no signal submissions.
    - Use Hypothesis to generate arbitrary states, warmup counts, signal values, and kill switch states.
    - Tag each: `# Feature: strategy-dispatcher-computation-budget, Property N: Title`
    - **Validates: Requirements 2.1, 2.8, 2.3, 2.5, 2.6, 14.1, 14.2, 14.3, 14.4**
    - _Requirements: 2.1, 2.8, 2.3, 2.5, 2.6, 14.1, 14.2, 14.3, 14.4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_2 or property_4 or property_6"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 11. Layer 5 — Strategy activation/deactivation lifecycle
  - [x] 11.1 Implement `_activate_strategies()`, `_activate_single_strategy()`, and `_deactivate_strategy()` in `src/execution/dispatcher.py`
    - Implement `async def _activate_strategies(self, task_group: asyncio.TaskGroup) -> None`:
      - Read `config.execution.strategies` list. If empty → log WARNING "No strategies configured — dispatcher will idle".
      - Log orphan dispatch override warnings from `_orphan_dispatch_keys`.
      - Track `activated_names: set[str]` for duplicate detection.
      - For each strategy name, call `_activate_single_strategy()`.
    - Implement `async def _activate_single_strategy(self, strategy_name: str, task_group: asyncio.TaskGroup, activated_names: set[str]) -> None`:
      - Resolve module path: `Path("src/strategy/implementations") / f"{strategy_name}.py"`.
      - Call `validate_strategy_module(module_path)` — reject on any ERROR violation with `[STRATEGY.EXEC] ERROR` log.
      - Call `load_strategy_class(module_path)` — catch `FileNotFoundError`, `ImportError`, `TypeError`.
      - Instantiate strategy class with stored parameters (if available from config).
      - Validate `strategy.name`, `strategy.timeframe`, `strategy.min_warmup_bars`.
      - Duplicate name check: if `strategy.name in activated_names` → log ERROR, skip.
      - Capital weight check: if `strategy.name not in config.capital.strategy_weights` → log ERROR, skip (do NOT create DB entry).
      - Check DB state via `state_persistence.get_state()`: if `"disabled"` → log WARNING, skip.
      - Register strategy in DB: `state_persistence.register_strategy(strategy.name, "promoted")`.
      - Transition to `"active"` via `state_persistence.transition_state()`.
      - Register in EM via `execution_manager.register_strategy()`.
      - Resolve dispatch mode via `_resolve_dispatch_mode()`.
      - Persist dispatch mode via `state_persistence.update_dispatch_mode()`.
      - Create `_ActiveStrategy` instance with `ComputationBudgetEnforcer`.
      - Subscribe to FeedManager (Mode A) or prepare polling (Mode B).
      - Start dispatch task in TaskGroup.
      - Add `strategy.name` to `activated_names`.
    - Implement `async def _deactivate_strategy(self, active: _ActiveStrategy, reason: str) -> None`:
      - Cancel dispatch task via `active.task.cancel()`.
      - Await task completion (suppress `CancelledError`).
      - Unsubscribe from FeedManager (Mode A) or stop polling (Mode B).
      - Deregister from EM via `execution_manager.deregister_strategy()`.
      - Transition state via `state_persistence.transition_state()`.
    - _Requirements: 1.6, 1.7, 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 9.1, 9.2, 9.3, 9.4, 9.5, 12.1, 12.4, 16.2_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Tasks 9.1, 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: High

  - [x]* 11.2 Write unit tests for strategy activation lifecycle
    - Test successful activation: strategy file exists, VG-02 passes, weight exists, DB state is "promoted" → strategy becomes active with task running.
    - Test missing strategy file: `FileNotFoundError` → ERROR logged, strategy skipped.
    - Test VG-02 failure: `validate_strategy_module()` returns ERROR violation → strategy skipped.
    - Test `ImportError` from `load_strategy_class()` → strategy skipped.
    - Test duplicate name: two strategies with same `BaseStrategy.name` → second rejected with ERROR.
    - Test missing capital weight: strategy name not in `config.capital.strategy_weights` → ERROR, no DB entry created.
    - Test DB state `"disabled"` → WARNING logged, strategy skipped.
    - Test DB state `"active"` or `"promoted"` → strategy activated normally.
    - Test no DB entry → new entry created with `"promoted"`, then transitioned to `"active"`.
    - Test empty `config.execution.strategies` → WARNING "No strategies configured", no activation attempts.
    - Test orphan dispatch override: key in `strategy_dispatch_modes` not in `strategies` → WARNING logged.
    - Test deactivation: task cancelled, FeedManager unsubscribed, EM deregistered, state transitioned.
    - Test dispatch mode persisted to `strategy_state.dispatch_mode` column.
    - Mock all dependencies.
    - _Requirements: 1.6, 1.7, 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 9.4, 12.1, 12.4, 16.2, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "activate or deactivate"`
    - **Estimated Complexity**: High

  - [x]* 11.3 Write property tests for activation gating and boot phase gating (Properties 7, 19)
    - **Property 7: Activation Gating — Weight, Security, and Uniqueness** — for any strategy: if not in weights → rejected; if VG-02 fails → rejected; if duplicate name → rejected. No rejected strategy gets DB state `"active"`.
    - **Property 19: Boot Phase Gating** — for any session phase other than `"operational"`, no strategies are activated and no signals dispatched.
    - Use Hypothesis to generate combinations of valid/invalid strategy configs.
    - Tag each: `# Feature: strategy-dispatcher-computation-budget, Property N: Title`
    - **Validates: Requirements 5.2a, 5.3f, 5.4, 1.5**
    - _Requirements: 5.2, 5.4, 1.5_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_7 or property_19"`
    - **Estimated Complexity**: Medium

- [x] 12. Verify Layer 5
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 13. Layer 6 — Isolation protocol
  - [x] 13.1 Implement `_isolate_strategy()` and `_cancel_strategy_orders()` in `src/execution/dispatcher.py`
    - Implement `async def _isolate_strategy(self, active: _ActiveStrategy, reason: str) -> None`:
      - Step (a): `state_persistence.transition_state(active.name, "isolated", reason=reason)`. Catch `StateTransitionError` — log ERROR, continue.
      - Step (b): `_cancel_strategy_orders(active.name)`. Catch Exception — log ERROR, continue.
      - Step (c): Unsubscribe from FeedManager (Mode A) / stop polling (Mode B). Catch Exception — log ERROR, continue.
      - Step (d): `execution_manager.deregister_strategy(active.name)`. Catch Exception — log ERROR, continue.
      - Step (e): Log `[STRATEGY.EXEC] CRITICAL` with reason, strategy name, elapsed time.
      - Step (f): Send HIGH-priority alert via `self._notifier` if available. Catch Exception — log ERROR, continue.
      - Remove from `self._active_strategies` dict.
      - Do NOT touch virtual ledger positions — they remain for risk monitoring.
    - Implement `async def _cancel_strategy_orders(self, strategy_name: str) -> None`:
      - Open read-only connection to `audit_db_path`.
      - Query: `SELECT order_id FROM order_audit WHERE strategy_name = ? AND status IN ('SUBMITTED', 'PARTIAL_FILL')`.
      - For each `order_id`: call `self._gateway.cancel_order(order_id)`.
      - Log each cancellation at `[ORDER.MGMT] INFO`.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Medium

  - [x]* 13.2 Write unit tests for isolation protocol
    - Test full isolation sequence: all 6 steps execute, strategy removed from active dict.
    - Test step (a) `StateTransitionError` → ERROR logged, remaining steps still execute.
    - Test step (b) exception → ERROR logged, remaining steps still execute.
    - Test step (c) exception → ERROR logged, remaining steps still execute.
    - Test step (f) notifier exception → ERROR logged, isolation still completes.
    - Test virtual ledger positions NOT removed after isolation.
    - Test `_cancel_strategy_orders()` queries audit DB and calls `gateway.cancel_order()` for each open order.
    - Test `_cancel_strategy_orders()` with no open orders → no cancel calls.
    - Test isolation count auto-disable at 3: `transition_state()` handles this internally — verify dispatcher catches `StateTransitionError` if auto-disable fails.
    - Test data exception threshold: 5 consecutive failures → isolation triggered with reason `"consecutive_data_exceptions"`.
    - Test data exception counter resets on successful delivery.
    - Mock all dependencies.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "isolat"`
    - **Estimated Complexity**: Medium

  - [x]* 13.3 Write property tests for isolation (Properties 1, 8, 9)
    - **Property 1: Fault Isolation Preserves Other Strategies** — for N strategies, if one raises Exception, the remaining N-1 continue unaffected.
    - **Property 8: Isolation Protocol Completeness** — all steps execute in order. Step failure does not prevent subsequent steps. Virtual ledger positions retained.
    - **Property 9: Data Exception Threshold** — consecutive counter increments on failure, resets on success. At exactly 5, isolation triggers.
    - Use Hypothesis to generate N-strategy setups and fault injection patterns.
    - Tag each: `# Feature: strategy-dispatcher-computation-budget, Property N: Title`
    - **Validates: Requirements 1.2, 4.3, 4.5, 4.1, 4.7, 4.2**
    - _Requirements: 1.2, 4.3, 4.5, 4.1, 4.7, 4.2_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_1 or property_8 or property_9"`
    - **Estimated Complexity**: Medium

- [x] 14. Verify Layer 6
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 15. Layer 7 — Mode A dispatch loop
  - [x] 15.1 Implement `_dispatch_mode_a_loop()` in `src/execution/dispatcher.py`
    - Implement `async def _dispatch_mode_a_loop(self, active: _ActiveStrategy) -> None`:
      - Enter infinite loop: `while not self._kill_switch_event.is_set()`.
      - Await bar event from `active.consumer_queue` with timeout (use `asyncio.wait_for` with bar period timeout).
      - On event: increment `active.bars_delivered`.
      - Call `feed_manager.get_bar_window(active.con_id, active.timeframe)` to get rolling DataFrame.
      - If DataFrame empty and `bars_delivered >= min_warmup_bars`: increment `data_exception_counter`, check threshold (5 → isolate), continue.
      - Check feed staleness: if stale → log WARNING, skip dispatch, continue.
      - Get last price: `feed_manager.get_last_price(active.con_id)`.
      - Extract `bar_close_time` from event dict.
      - Call `_dispatch_bar(active, bar_close_time, df, last_price)`.
      - On `asyncio.CancelledError` → exit cleanly.
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Medium

  - [x]* 15.2 Write unit tests for Mode A dispatch loop
    - Test bar event received → `get_bar_window()` called → `_dispatch_bar()` invoked.
    - Test empty DataFrame with warmup met → data exception counter incremented.
    - Test 5 consecutive empty DataFrames → isolation triggered.
    - Test stale feed → dispatch skipped, WARNING logged.
    - Test kill switch set → loop exits.
    - Test task cancellation → loop exits cleanly.
    - Test `bars_delivered` incremented on each bar event.
    - Test per-strategy queue isolation: events for other contracts ignored.
    - Mock feed_manager, gateway, execution_manager.
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "mode_a"`
    - **Estimated Complexity**: Medium

  - [x]* 15.3 Write property test for per-strategy task and queue independence (Property 12)
    - **Property 12: Per-Strategy Task and Queue Independence** — for N strategies in Mode A, each has its own Task and Queue. Cancellation of one does not affect another.
    - Use Hypothesis to generate N=2..5 strategy configs. Activate all, cancel one task, verify remaining tasks still running.
    - Tag: `# Feature: strategy-dispatcher-computation-budget, Property 12: Per-Strategy Task and Queue Independence`
    - **Validates: Requirements 1.1, 6.2, 9.5**
    - _Requirements: 1.1, 6.2, 9.5_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_12"`
    - **Estimated Complexity**: Medium

- [x] 16. Verify Layer 7
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 17. Layer 8 — Mode B dispatch loops (intraday + daily)
  - [x] 17.1 Implement `_dispatch_mode_b_loop()` and `_initial_warmup_fill()` in `src/execution/dispatcher.py`
    - Implement `async def _dispatch_mode_b_loop(self, active: _ActiveStrategy) -> None`:
      - Perform initial warmup fill via `_initial_warmup_fill()`.
      - Enter polling loop: compute next bar boundary, sleep until it, then:
        - Fetch latest bars via `_HistoricalBarFetcher.fetch_bars()` with `durationStr` for one bar period.
        - Validate each bar: UTC-aware timestamp, finite non-NaN OHLCV, non-negative volume. Discard invalid bars with WARNING.
        - Append to `active.rolling_window` (deque with maxlen `min_warmup_bars + 50`).
        - Deduplicate by timestamp before inserting into the rolling window: if the bar's timestamp already exists in the deque (checked via the last N entries), skip the duplicate bar. This prevents overlapping bars from consecutive `reqHistoricalData` calls (same pattern as `data_pipeline.md` §3 — "deduplicate overlapping bars at chunk boundaries using timestamp as dedup key").
        - For higher timeframes: aggregate base bars via `fold_bars()`.
        - Build `pd.DataFrame` from rolling window.
        - Fetch snapshot price (if `mode_b_mtm_snapshots` enabled). Fall back to bar close on failure.
        - Call `_dispatch_bar()`.
      - On fetch failure (timeout, pacing, IBKR errors): log WARNING, increment `data_exception_counter`, skip cycle. At 5 → isolate.
      - On `asyncio.CancelledError` → exit cleanly.
    - Implement `async def _initial_warmup_fill(self, active: _ActiveStrategy) -> None`:
      - Compute required bars: `active.min_warmup_bars + 50`.
      - Fetch via `_HistoricalBarFetcher.fetch_bars()` with appropriate `durationStr` from `_WARMUP_DURATION_MAP`.
      - Populate `active.rolling_window`.
      - Set `active.bars_delivered` to count of bars fetched.
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9, 7.10, 7.11, 13.1, 13.2, 13.3_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Tasks 9.1, 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: High

  - [x] 17.2 Implement `_dispatch_daily_loop()` and Mode B pacing feasibility check in `src/execution/dispatcher.py`
    - Implement `async def _dispatch_daily_loop(self, active: _ActiveStrategy) -> None`:
      - Enter loop: compute next daily wake time (15:50:00 US/Eastern → UTC).
      - Check `_is_trading_day()` — skip weekends with INFO log.
      - Sleep until wake time.
      - Check `active.has_waked_today` — prevent double-wake.
      - Fetch daily bars via `_HistoricalBarFetcher.fetch_bars()` with `barSizeSetting="1 day"`.
      - Construct DataFrame where latest bar is yesterday's completed bar (today NOT visible).
      - Fetch snapshot price at wake time.
      - Call `_dispatch_bar()`.
      - Set `active.has_waked_today = True`. Reset at midnight UTC.
      - Verify signal generated and submitted before 15:55 ET deadline.
      - On `asyncio.CancelledError` → exit cleanly.
    - For initial implementation, early-close detection is best-effort: if `ContractDetails.tradingHours` was cached during FeedManager subscription (Mode A) or contract detail request, parse it to detect early-close days. If not available (Mode B without prior contract detail fetch), fall back to standard 15:50 ET wake. Parsing `tradingHours` format: semicolon-separated date ranges like "20260919:0930-20260919:1300" where the close time indicates an early close.
    - Implement pacing feasibility check called during activation for Mode B strategies:
      - Count Mode B strategies at same timeframe.
      - Total pacing cost = `count × 11 seconds`.
      - If > 80% of bar period → WARNING.
      - If > bar period → reject activation with ERROR.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 7.11_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 17.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: High

  - [x]* 17.3 Write unit tests for Mode B dispatch loops
    - Test Mode B intraday: sleep → fetch → validate → fold → dispatch cycle.
    - Test Mode B bar validation: invalid bar (NaN OHLCV) → discarded with WARNING, valid bars kept.
    - Test Mode B rolling window depth: maxlen = `min_warmup_bars + 50`.
    - Test Mode B fetch failure → data exception counter incremented, cycle skipped.
    - Test Mode B 5 consecutive fetch failures → isolation triggered.
    - Test Mode B pacing: 11s sleep called after fetch.
    - Test Mode B snapshot MtM: snapshot price used for `last_price`.
    - Test Mode B snapshot failure: falls back to bar close price, WARNING logged.
    - Test daily wake scheduling: wake at 15:50 ET (converted to UTC).
    - Test daily weekend skip: Saturday/Sunday → INFO logged, no wake.
    - Test daily single-wake: `has_waked_today` prevents double invocation.
    - Test daily lookahead prevention: latest bar is yesterday, today NOT visible.
    - Test daily exempt from no-fly zone.
    - Test initial warmup fill: fetches `min_warmup_bars + 50` bars, populates rolling window.
    - Test pacing feasibility: 3 strategies × 11s = 33s, bar period 300s → passes (WARNING if > 80%).
    - Test pacing infeasibility: 28 strategies × 11s = 308s, bar period 300s → rejected with ERROR.
    - Mock gateway, fetcher, feed_manager.
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.8, 7.10, 7.11, 8.1, 8.2, 8.3, 8.4, 8.6, 8.8, 13.1, 13.3, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Tasks 17.1, 17.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "mode_b or daily or warmup_fill or pacing"`
    - **Estimated Complexity**: High

  - [x]* 17.4 Write property tests for Mode B (Properties 15, 16, 17)
    - **Property 15: Daily Strategy Lookahead Prevention** — for any daily strategy at wake time, the DataFrame has yesterday's bar as the most recent row. Today's bar absent.
    - **Property 16: Mode B Initial Warmup Fill** — for any Mode B strategy with `min_warmup_bars = W`, the initial fetch requests at least `W + 50` bars.
    - **Property 17: Mode B Pacing Feasibility Check** — for any set of Mode B strategies, if total pacing > bar period, activation is rejected.
    - Use Hypothesis to generate various warmup counts, strategy counts, and timeframes.
    - Tag each: `# Feature: strategy-dispatcher-computation-budget, Property N: Title`
    - **Validates: Requirements 8.4, 7.10, 7.11**
    - _Requirements: 8.4, 7.10, 7.11_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: Tasks 17.1, 17.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v -k "property_15 or property_16 or property_17"`
    - **Estimated Complexity**: Medium

- [x] 18. Verify Layer 8
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures).

- [x] 19. Layer 9 — StrategyDispatcher orchestration: `run()` and `_wait_for_operational()`
  - [x] 19.1 Implement `run()` and `_wait_for_operational()` in `src/execution/dispatcher.py`
    - Implement `async def _wait_for_operational(self) -> None`:
      - Poll `self._state_persistence.get_session_state()` every 0.5s.
      - Return when `phase == "operational"`.
      - Exit immediately if `self._kill_switch_event.is_set()` or `self._shutdown_event.is_set()`.
    - Implement `async def run(self, shutdown_event: asyncio.Event) -> None`:
      - Store `self._shutdown_event = shutdown_event`.
      - Call `_wait_for_operational()`.
      - If kill switch or shutdown already set → return immediately.
      - Create `asyncio.TaskGroup` context.
      - Call `_activate_strategies(task_group)`.
      - Await until `shutdown_event.is_set()` or `kill_switch_event.is_set()` (use `asyncio.wait` on two event waiters).
      - On exit: cancel all strategy tasks, await completion, clean up.
      - Log `[STRATEGY.EXEC] INFO` on clean shutdown or `[STRATEGY.EXEC] CRITICAL` on kill switch.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.8, 1.9, 14.1, 14.3, 14.5_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Tasks 11.1, 15.1, 17.1, 17.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Medium

  - [x]* 19.2 Write integration tests for full dispatcher lifecycle
    - Test full lifecycle: operational phase → activate 2 strategies → deliver bars → signals submitted → shutdown event → clean exit.
    - Test kill switch during dispatch: activate strategies → set kill switch → all tasks cancelled, no signals after kill.
    - Test non-operational phase: `_wait_for_operational()` blocks until phase becomes `"operational"`.
    - Test shutdown event during `_wait_for_operational()` → exits without activation.
    - Test mixed-mode operation: one Mode A + one Mode B strategy in same TaskGroup.
    - Test isolation during run: strategy faults → isolation protocol → other strategies continue.
    - Test empty strategies list: dispatcher runs but idles, exits on shutdown.
    - Test strategy activation failure mid-batch: first strategy fails, second still activates.
    - Mock all external dependencies.
    - _Requirements: 1.1, 1.2, 1.4, 1.5, 1.7, 9.5, 14.1, 14.3, NFR-2, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 19.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "run or lifecycle or integration"`
    - **Estimated Complexity**: High

- [x] 20. Verify Layer 9
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/test_dispatcher.py tests/unit/execution/test_dispatcher_properties.py -x --tb=short` (zero failures), ask the user if questions arise.

- [x] 21. Layer 10 — Package exports and import-linter verification
  - [x] 21.1 Add `StrategyDispatcher` and `ComputationBudgetEnforcer` to `src/execution/__init__.py`
    - Import `StrategyDispatcher` and `ComputationBudgetEnforcer` from `src.execution.dispatcher`.
    - Add both to `__all__` list in alphabetical position.
    - Do NOT export `_HistoricalBarFetcher` or `_ActiveStrategy` — these are private implementation details.
    - _Requirements: 1.8, 1.9, 17.1_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Task 19.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 21.2 Verify import-linter contracts and package exports
    - Run `lint-imports` and verify zero violations.
    - Verify `src/execution/dispatcher.py` does NOT import from `src/backtest/`, `src/dashboard/`, or `src/notifications/` directly.
    - Verify `src/execution/dispatcher.py` imports from `src/gateway/` only via type annotations (duck-typed gateway via constructor injection).
    - Verify `from src.execution import StrategyDispatcher, ComputationBudgetEnforcer` works.
    - _Requirements: 17.1, 17.2, 17.3_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 21.1 must be complete
    - **Testing Criteria**: `lint-imports && python -c "from src.execution import StrategyDispatcher, ComputationBudgetEnforcer"`
    - **Estimated Complexity**: Low

- [x] 22. Verify Layer 10
  - Ensure all checks pass: `ruff check src/execution/` (zero violations), `lint-imports` (all contracts pass), `pytest tests/unit/execution/ -x --tb=short` (zero regressions).

- [x] 23. Layer 11 — Final verification and remaining property tests
  - [x]* 23.1 Run full property test suite and verify all 20 properties
    - Verify all 20 correctness properties from design.md are covered by property tests in `test_dispatcher_properties.py`.
    - Confirm property test tag format: `# Feature: strategy-dispatcher-computation-budget, Property N: Title`.
    - Run full suite: minimum 100 iterations per property.
    - Properties covered by layer: P1 (L6), P2 (L4), P3 (L1), P4 (L4), P5 (L3), P6 (L4), P7 (L5), P8 (L6), P9 (L6), P10 (L2), P11 (L3), P12 (L7), P13 (L3), P14 (L3), P15 (L8), P16 (L8), P17 (L8), P18 (L1), P19 (L5), P20 (L3).
    - _Requirements: NFR-4_
    - **Files Modified**: `tests/unit/execution/test_dispatcher_properties.py`
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher_properties.py -v --tb=short`
    - **Estimated Complexity**: Low

- [x] 24. Final checkpoint — Full test suite verification
  - Ensure all checks pass: `ruff check .` (zero violations across entire project), `ruff format --check .` (zero formatting violations), `pytest tests/ -x --tb=short` (zero failures across entire test suite), `lint-imports` (all architectural contracts pass). Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from design.md
- Unit tests validate specific examples and edge cases
- ALL external dependencies (gateway, FeedManager, StatePersistence, ExecutionManager) are mocked — no live TWS connection required
- Primary test file: `tests/unit/execution/test_dispatcher.py`
- Property test file: `tests/unit/execution/test_dispatcher_properties.py`
- The `_HistoricalBarFetcher` is a private helper class inside `dispatcher.py`, NOT a reusable library
- `fold_bars()` is a static method duplicating 12 lines from `TimeframeAggregator._fold()` to avoid cross-package dependency — this is intentional per design.md anti-overengineering compliance
- The scoped `except Exception` wrapping `generate_signals()` is the ONE acceptable use in the live path per execution_live.md §2 and the friction log entry

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3"] },
    { "id": 1, "tasks": ["1.4", "1.5", "1.6", "3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3", "3.4", "5.1"] },
    { "id": 3, "tasks": ["5.2", "5.3", "7.1", "7.2"] },
    { "id": 4, "tasks": ["7.3", "7.4", "9.1"] },
    { "id": 5, "tasks": ["9.2", "9.3", "11.1"] },
    { "id": 6, "tasks": ["11.2", "11.3", "13.1"] },
    { "id": 7, "tasks": ["13.2", "13.3", "15.1"] },
    { "id": 8, "tasks": ["15.2", "15.3", "17.1"] },
    { "id": 9, "tasks": ["17.2"] },
    { "id": 10, "tasks": ["17.3", "17.4", "19.1"] },
    { "id": 11, "tasks": ["19.2", "21.1"] },
    { "id": 12, "tasks": ["21.2", "23.1"] }
  ]
}
```
