# Implementation Plan: Theoretical Performance Monitor (Feature 8.4)

## Overview

Leaf-first implementation delivering the `TheoreticalPerformanceMonitor` class in `src/execution/theoretical_monitor.py`, the `rebalance_cycles` DDL in `src/execution/state.py`, integration hooks in three existing classes (`StrategyDispatcher`, `UniverseRebalanceScheduler`, `ExecutionManager`), and a CLI `execution-report` subcommand in `src/cli/research/commands.py`. Layer 1 adds the `_DDL_REBALANCE_CYCLES` constant to `StatePersistence` and integrates it into the table creation sequence. Layer 2 creates the standalone monitor module with its own WAL-mode SQLite connection and implements the five core methods: `register_cycle()` (pending row INSERT), `capture_orders_from_audit()` (SELECT order_audit → UPDATE submitted_orders_json with full bracket set including parent_id), `update_fills()` (re-derive actual_fills_json from order_audit entry orders via `parent_id IS NULL`, evaluate terminal readiness via `_classify_cycle_status()`), and `sweep_pending_cycles()` (batch terminal-readiness evaluation). All five methods wrap their bodies in `sqlite3.DatabaseError` try/except for the non-blocking guarantee. Layer 3 implements the PnL finalization engine: `finalize_cycle_pnl()` with Decimal arithmetic via `to_execution_decimal()` for BUY/SELL directional PnL, slippage BPS computation, entry-order-only filtering, and all edge cases (missing close prices, unknown rebalance_id, re-finalization, PrecisionError); `finalize_batch()` for date-scoped iteration; and `get_stale_cycles()` for auto-repair querying. Layer 4 modifies the three existing classes to inject the monitor as an optional constructor parameter and add monitoring calls at the design-specified integration points — UUID4 generation + `register_cycle()` in `_dispatch_bar()` Step 16, `register_cycle()` + `capture_orders_from_audit()` in `_run_rebalance_cycle()`, and `update_fills()` in `on_order_status()` after the audit row UPDATE. Layer 5 builds the CLI `execution-report` subcommand with report mode (parameterized SQL, JSON parsing, table formatting), summary mode (aggregate statistics including mean/median slippage), finalize mode (TWS fetch with 11s pacing, ParquetStore fallback, staleness tagging, `first_stale_at` setting), and auto-repair (`_auto_repair_stale_cycles()` called after `_cmd_update()`). Layer 6 updates package exports and runs the full verification gate. Property-based tests (Hypothesis) validate all 13 correctness properties from the design document.

## Tasks

- [x] 1. Layer 1 — DDL and table creation (leaf, zero dependencies)
  - [x] 1.1 Add `_DDL_REBALANCE_CYCLES` constant and integrate into `StatePersistence` table creation in `src/execution/state.py`
    - Add `_DDL_REBALANCE_CYCLES` string constant with the `CREATE TABLE IF NOT EXISTS rebalance_cycles` DDL matching the design.md schema: `rebalance_id TEXT PRIMARY KEY`, `strategy_name TEXT NOT NULL`, `strategy_type TEXT NOT NULL`, `timestamp TEXT NOT NULL`, `target_portfolio_json TEXT`, `submitted_orders_json TEXT`, `actual_fills_json TEXT`, `end_prices_json TEXT`, `theoretical_pnl REAL`, `actual_pnl REAL`, `slippage_bps REAL`, `price_source TEXT`, `first_stale_at TEXT`, `status TEXT NOT NULL DEFAULT 'pending'`.
    - Append the new DDL to the `_STATE_DB_DDLS` tuple (currently 5 elements, becomes 6). Update the `_create_tables()` docstring from "Create all 5 state DB tables" to "Create all 6 state DB tables".
    - Add `CREATE INDEX IF NOT EXISTS idx_order_audit_rebalance_id ON order_audit(rebalance_id)` to optimize the monitor's fill-tracking and status-classification queries. This index is created alongside the rebalance_cycles table in `StatePersistence.__aenter__()`.
    - Add `CREATE INDEX IF NOT EXISTS idx_rebalance_cycles_status ON rebalance_cycles(status)` to optimize `sweep_pending_cycles()` which queries `WHERE status = 'pending'`.
    - Verify the table is created idempotently — `CREATE TABLE IF NOT EXISTS` ensures no error on repeated calls.
    - _Requirements: Req 10.1, 10.2, 10.3, 10.4_
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (leaf addition to existing module)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write unit tests for DDL execution and idempotent table creation
    - Test that `StatePersistence.__aenter__()` creates the `rebalance_cycles` table with all 14 columns by querying `PRAGMA table_info(rebalance_cycles)`.
    - Test idempotent creation: calling `_create_tables()` twice does not raise.
    - Test `rebalance_id` is the primary key via `PRAGMA table_info` inspection.
    - Test `status` column defaults to `'pending'` by inserting a row without explicit status.
    - _Requirements: Req 10.1, 10.2, 10.4_
    - **Requirement Trace**: Req 10.1, 10.2, 10.4
    - **Files Modified**: `tests/unit/execution/test_state.py` (extend existing)
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "rebalance_cycles" --tb=short`
    - **Estimated Complexity**: Low

- [x] 2. Checkpoint — Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/test_state.py -x --tb=short` (zero failures, including all pre-existing state tests — zero regressions).

- [x] 3. Layer 2 — TheoreticalPerformanceMonitor skeleton and core methods (own DB connection)
  - [x] 3.1 Create `src/execution/theoretical_monitor.py` module with constructor, constants, and `close()` method
    - Create `src/execution/theoretical_monitor.py` with module docstring describing the system-wide execution quality observer (Req 11, 16).
    - Add imports: `sqlite3`, `json`, `logging`, `pathlib.Path`, `datetime`, `decimal.Decimal`, `typing.Any`.
    - Add module-level `logger = logging.getLogger(__name__)` and domain constant `_DOMAIN = {"domain": "[ORDER.MGMT]"}`.
    - Add `_TERMINAL_STATUSES: frozenset[str] = frozenset({"FILLED", "CANCELLED", "CANCELLED_EXPIRED", "REJECTED", "BURNED", "ABORTED_KILL_SWITCH", "SUBMIT_FAILED"})` — broker-side terminal statuses verified against `ExecutionManager._map_ibapi_status()`, internal terminal statuses verified against `mark_burned_orders()` (BURNED), kill switch guard (ABORTED_KILL_SWITCH), and gateway error handling (SUBMIT_FAILED).
    - Add `_DDL_REBALANCE_CYCLES` as a local constant (same DDL as state.py, for the monitor's own `CREATE TABLE IF NOT EXISTS` safety net).
    - Implement `__init__(self, state_db_path: Path) -> None` that opens an independent `sqlite3.connect()` with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`, executes the local DDL for belt-and-suspenders table creation, and stores `self._conn`.
    - Implement `close(self) -> None` that closes the SQLite connection.
    - Add `__all__: list[str]` containing `"TheoreticalPerformanceMonitor"`.
    - _Requirements: Req 1.4, 10.2, 11.1, 16.1, 16.2, 16.3, 18.1, 18.2_
    - **Requirement Trace**: Req 1.4, 10.2, 11.1, 16.1, 16.2, 16.3, 18.1, 18.2
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Task 1.1 must be complete (DDL defined)
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `register_cycle()` in `src/execution/theoretical_monitor.py`
    - Implement `register_cycle(self, rebalance_id: str, strategy_name: str, strategy_type: str, target_json: str) -> None` that INSERTs a new row into `rebalance_cycles` with `status="pending"`, the current UTC wall-clock time as ISO 8601 timestamp, and all PnL columns NULL.
    - Wrap the entire method body in `try: ... except sqlite3.DatabaseError as exc:` — log WARNING with domain `[ORDER.MGMT]`, return normally (Req 11 non-blocking).
    - Also catch `sqlite3.IntegrityError` (duplicate PK) — log WARNING with the rebalance_id, return normally.
    - Log at INFO on successful registration: cycle rebalance_id, strategy_name, strategy_type.
    - _Requirements: Req 1.2, 1.3, 1.4, 1.5, 11.1, 18.3_
    - **Requirement Trace**: Req 1.2, 1.3, 1.4, 1.5, 11.1, 18.3
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `capture_orders_from_audit()` in `src/execution/theoretical_monitor.py`
    - Implement `capture_orders_from_audit(self, rebalance_id: str) -> None` that SELECTs from `order_audit WHERE rebalance_id = ?` extracting `symbol`, `action`, `quantity`, `limit_price`, `aux_price`, `order_id`, `parent_id` for each row.
    - Build a JSON array of dicts where `quantity`, `limit_price`, `aux_price` are numeric values (not strings), NULL values serialized as JSON `null`, and `parent_id` is integer or null (Req 2.2, 2.4).
    - UPDATE the matching `rebalance_cycles` row's `submitted_orders_json` with the JSON string.
    - Include ALL orders in the bracket set (parent entry + TP child + SL child) for audit completeness (Req 2.4).
    - Wrap in non-blocking `try/except sqlite3.DatabaseError` — log WARNING, continue.
    - Log at DEBUG on successful capture.
    - _Requirements: Req 2.1, 2.2, 2.3, 2.4, 11.1, 18.5_
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 11.1, 18.5
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Implement `update_fills()` and `_classify_cycle_status()` in `src/execution/theoretical_monitor.py`
    - Implement private `_classify_cycle_status(self, rebalance_id: str) -> str | None` that SELECTs `status, filled_qty` from `order_audit WHERE rebalance_id = ? AND parent_id IS NULL` (entry orders only), checks if all rows have statuses in the 7-member terminal set (4 broker-side: FILLED, CANCELLED, CANCELLED_EXPIRED, REJECTED; 3 internal: BURNED, ABORTED_KILL_SWITCH, SUBMIT_FAILED), and returns `"complete"` (all filled), `"partial"` (some filled, some not), `"aborted"` (none filled), or `None` (not yet terminal or zero rows).
    - Implement `update_fills(self, rebalance_id: str) -> None` that: (a) SELECTs fill data from `order_audit WHERE rebalance_id = ? AND parent_id IS NULL` to build `actual_fills_json` array with `symbol`, `action`, `filled_qty`, `avg_fill_price`, `perm_id` per row where `filled_qty > 0`; (b) UPDATEs `actual_fills_json` on the `rebalance_cycles` row; (c) calls `_classify_cycle_status()` and, if non-None AND current status is `"pending"`, UPDATEs the `status` field.
    - Guard against modifying terminal statuses: if current `status` is in `{"complete", "partial", "aborted"}`, do NOT update (Req 4.6).
    - Wrap in non-blocking `try/except sqlite3.DatabaseError` — log WARNING, continue.
    - Log at INFO for status transitions, DEBUG for fill updates.
    - _Requirements: Req 3.1, 3.2, 3.3, 4.1, 4.2, 4.3, 4.4, 4.6, 11.1, 18.3, 18.5_
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 4.1, 4.2, 4.3, 4.4, 4.6, 11.1, 18.3, 18.5
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: High

  - [x] 3.5 Implement `sweep_pending_cycles()` in `src/execution/theoretical_monitor.py`
    - Implement `sweep_pending_cycles(self) -> int` that SELECTs all `rebalance_cycles` rows with `status="pending"`, calls `_classify_cycle_status()` for each, transitions qualifying cycles, and returns the count of rows transitioned.
    - Log at INFO for each transition with rebalance_id and new status.
    - Wrap in non-blocking `try/except sqlite3.DatabaseError` — log WARNING, return 0.
    - _Requirements: Req 4.5, 4.6, 17.1, 17.2, 17.3, 17.4, 18.3_
    - **Requirement Trace**: Req 4.5, 4.6, 17.1, 17.2, 17.3, 17.4, 18.3
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Task 3.4 must be complete (reuses `_classify_cycle_status()`)
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.6 Write unit tests for all Layer 2 methods
    - Use `sqlite3.connect(":memory:")` with both `order_audit` and `rebalance_cycles` DDLs pre-created for each test. Construct `TheoreticalPerformanceMonitor` by passing a temp file path (or monkey-patch `__init__` to accept an existing connection for test isolation).
    - Test `register_cycle()`: row inserted with status="pending", all PnL columns NULL, timestamp is ISO 8601 UTC. Test duplicate rebalance_id logs WARNING and returns normally. Test `sqlite3.DatabaseError` is caught and logged (inject via read-only DB or connection close).
    - Test `capture_orders_from_audit()`: pre-populate `order_audit` with a bracket set (entry + TP + SL). Verify `submitted_orders_json` contains all 3 orders, `limit_price` is numeric or null for STP orders, `aux_price` is numeric or null, `parent_id` distinguishes entry (null) from children (integer). Test with zero matching rows — no crash, no update.
    - Test `update_fills()`: pre-populate `order_audit` with entry orders in various states. Verify `actual_fills_json` includes only orders with `filled_qty > 0`. Test status transition: all FILLED → "complete", mixed FILLED/CANCELLED → "partial", all CANCELLED → "aborted". Test status transition with internal terminal statuses: all BURNED → "aborted", mixed FILLED/ABORTED_KILL_SWITCH → "partial", all SUBMIT_FAILED → "aborted". Test pending with zero order_audit rows → stays pending. Test terminal status immutability (Req 4.6): cycle already "complete", call `update_fills()`, status unchanged.
    - Test `sweep_pending_cycles()`: create 3 pending cycles with different order states. Verify return count matches transitions. Verify non-pending cycles are untouched.
    - _Requirements: Req 1.2, 1.5, 2.1, 2.4, 3.1, 3.3, 4.1-4.6, 11.1, 17.1-17.4_
    - **Requirement Trace**: Req 1.2, 1.5, 2.1, 2.4, 3.1, 3.3, 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 11.1, 17.1, 17.2, 17.3, 17.4
    - **Files Modified**: `tests/unit/execution/test_theoretical_monitor.py`
    - **Dependencies**: Tasks 3.1-3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_theoretical_monitor.py -v --tb=short -k "not property"`
    - **Estimated Complexity**: High

  - [x]* 3.7 Write property-based tests for monitor core methods (Properties 1, 2, 6, 7, 9, 12)
    - **Property 1: Cycle registration creates exactly one row per rebalance_id** — For any valid rebalance_id, strategy_name, strategy_type, and target_json, calling `register_cycle()` results in exactly one row with `status="pending"` and all PnL columns NULL. **Validates: Req 1.2, 1.3, 10.1**
    - **Property 2: Order capture serializes all orders with correct numeric types** — For any list of submitted orders containing mixed LMT and STP order types, `submitted_orders_json` deserializes with numeric `quantity`, `limit_price` (numeric or null), `aux_price` (numeric or null), and `parent_id` (integer or null). **Validates: Req 2.1, 2.2, 2.4**
    - **Property 6: Cycle status transitions are idempotent for terminal states** — For any cycle in `{"complete", "partial", "aborted"}`, calling `update_fills()` or `sweep_pending_cycles()` does not modify the `status` field. **Validates: Req 4.6**
    - **Property 7: Status classification is deterministic given order_audit state** — For any set of order_audit rows with statuses drawn from the 7-member terminal set (FILLED, CANCELLED, CANCELLED_EXPIRED, REJECTED, BURNED, ABORTED_KILL_SWITCH, SUBMIT_FAILED), classification produces the same result regardless of row ordering. **Validates: Req 4.1, 4.2, 4.3, 4.4**
    - **Property 9: Monitor SQLite errors never propagate** — For any `sqlite3.DatabaseError` during a monitor write, the exception is caught and the caller continues without interruption. **Validates: Req 11.1**
    - **Property 12: Sweep pending cycles transitions count matches actual transitions** — The integer returned by `sweep_pending_cycles()` equals the number of rows whose status changed from "pending" to a terminal status. **Validates: Req 4.5, 17.3, 17.4**
    - Each property as a separate `@settings(max_examples=100)` Hypothesis test. Tag format: `# Feature: theoretical-performance-monitor, Property N: <title>`.
    - _Requirements: Req 1.2, 1.3, 2.1, 2.2, 2.4, 4.1-4.6, 10.1, 11.1, 17.3, 17.4_
    - **Requirement Trace**: Req 1.2, 1.3, 2.1, 2.2, 2.4, 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 10.1, 11.1, 17.3, 17.4
    - **Files Modified**: `tests/unit/execution/test_theoretical_monitor_properties.py`
    - **Dependencies**: Tasks 3.1-3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_theoretical_monitor_properties.py -v --tb=short`
    - **Estimated Complexity**: High

- [x] 4. Checkpoint — Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/theoretical_monitor.py` (zero violations), `pytest tests/unit/execution/test_theoretical_monitor.py tests/unit/execution/test_theoretical_monitor_properties.py -x --tb=short` (zero failures).

- [x] 5. Layer 3 — PnL finalization engine (depends on Layer 2)
  - [x] 5.1 Implement `finalize_cycle_pnl()` in `src/execution/theoretical_monitor.py`
    - Implement `finalize_cycle_pnl(self, rebalance_id: str, close_prices: dict[str, float], price_source: str) -> None` per design.md PnL Computation section.
    - Convert all float inputs to `decimal.Decimal` via `to_execution_decimal()` from `src/core/precision.py` before arithmetic (Req 12.1).
    - SELECT entry orders (`parent_id IS NULL`) from `order_audit WHERE rebalance_id = ?` for both Theoretical_PnL and Actual_PnL computation. Bracket children (`parent_id IS NOT NULL`) are excluded (Req 5.11).
    - Compute Theoretical_PnL: `+qty × (close − limit)` for BUY, `+qty × (limit − close)` for SELL (Req 5.2).
    - Compute Actual_PnL: same formula but using `filled_qty` and `avg_fill_price`. Orders with `filled_qty == 0` contribute zero (Req 5.3).
    - Compute Slippage_BPS: `(theo_pnl − actual_pnl) / abs(theo_notional) × 10000`. Zero if `theo_notional == 0` (Req 5.4, 5.5).
    - Convert final Decimal results to float only at the SQLite storage boundary (Req 12.3).
    - UPDATE `rebalance_cycles` with `theoretical_pnl`, `actual_pnl`, `slippage_bps`, `end_prices_json`, `price_source`.
    - Edge cases: missing close price for any symbol → log WARNING per symbol, do NOT update PnL fields (Req 5.8). Unknown rebalance_id → log WARNING, no modification (Req 5.9). Re-finalization → overwrite, log WARNING (Req 5.10). `PrecisionError` from `to_execution_decimal()` → log WARNING, skip PnL for cycle (Req 12.4).
    - Wrap in non-blocking `try/except sqlite3.DatabaseError`.
    - Log at INFO on successful finalization, WARNING on all failure paths.
    - _Requirements: Req 5.1-5.11, 12.1-12.4, 11.1, 18.3, 18.4_
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 5.10, 5.11, 12.1, 12.2, 12.3, 12.4, 11.1, 18.3, 18.4
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Tasks 3.1-3.5 must be complete (monitor class with core methods)
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: High

  - [x] 5.2 Implement `finalize_batch()` in `src/execution/theoretical_monitor.py`
    - Implement `finalize_batch(self, trading_date: str, close_prices: dict[str, float], price_source: str) -> int` that SELECTs all `rebalance_cycles` rows where the `timestamp` date portion matches `trading_date` (YYYY-MM-DD) and PnL fields are not yet populated, calls `finalize_cycle_pnl()` for each, and returns the count of cycles finalized.
    - Wrap in non-blocking `try/except sqlite3.DatabaseError`.
    - Log at INFO with trading_date and count of cycles finalized.
    - _Requirements: Req 6.1, 6.2, 6.3, 11.1, 18.3_
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 11.1, 18.3
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: Medium

  - [x] 5.3 Implement `get_stale_cycles()` in `src/execution/theoretical_monitor.py`
    - Implement `get_stale_cycles(self) -> list[dict[str, object]]` that SELECTs `rebalance_id`, `strategy_name`, `timestamp`, `submitted_orders_json`, `first_stale_at` FROM `rebalance_cycles WHERE price_source = 'parquet_stale'`.
    - Return list of dicts. Wrap in non-blocking `try/except` returning empty list on error.
    - _Requirements: Req 8.1, 11.1_
    - **Requirement Trace**: Req 8.1, 11.1
    - **Files Modified**: `src/execution/theoretical_monitor.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/theoretical_monitor.py`
    - **Estimated Complexity**: Low

  - [x]* 5.4 Write unit tests for PnL finalization
    - Test `finalize_cycle_pnl()` — BUY entry: close > limit → positive Theoretical_PnL. SELL entry: limit > close → positive Theoretical_PnL. Verify Decimal precision: compute expected values in Decimal, compare stored float results within `1e-8` tolerance.
    - Test slippage BPS: known inputs → verify `(theo − actual) / abs(theo_notional) × 10000` formula. Zero notional → slippage = 0.
    - Test entry-order-only filtering: cycle with entry + TP + SL bracket children, only entry order contributes to PnL.
    - Test missing close price: cycle has AAPL + MSFT orders, close_prices has only AAPL → WARNING logged, PnL fields NOT updated.
    - Test unknown rebalance_id → WARNING, no DB modification. Test re-finalization → overwrites, WARNING logged.
    - Test `PrecisionError` (NaN/Inf input) → WARNING, PnL skipped for cycle.
    - Test `finalize_batch()`: create 3 cycles for same date with different timestamps, verify all 3 finalized, return count = 3. Test date filtering: cycle on different date excluded.
    - Test `get_stale_cycles()`: insert 2 rows with `price_source="parquet_stale"` and 1 with `"parquet"`, verify only 2 returned.
    - _Requirements: Req 5.1-5.11, 6.1-6.3, 8.1, 12.1-12.4_
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 5.10, 5.11, 6.1, 6.2, 6.3, 8.1, 12.1, 12.2, 12.3, 12.4
    - **Files Modified**: `tests/unit/execution/test_theoretical_monitor.py` (extend)
    - **Dependencies**: Tasks 5.1-5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_theoretical_monitor.py -v --tb=short -k "finalize or stale or pnl"`
    - **Estimated Complexity**: High

  - [x]* 5.5 Write property-based tests for PnL engine (Properties 3, 4, 5, 8, 10)
    - **Property 3: PnL computation uses only entry orders** — For any cycle with entry + bracket children, PnL is identical regardless of bracket fill states. **Validates: Req 5.2, 5.3, 5.11**
    - **Property 4: Decimal round-trip preserves PnL precision** — For any finite non-NaN floats (prices, quantities), PnL via `to_execution_decimal()` → float storage is within `1e-8` of pure Decimal computation. **Validates: Req 12.1, 12.2, 12.3**
    - **Property 5: Slippage BPS is zero when theoretical notional is zero** — For any cycle where all entry orders have `quantity × limit_price == 0`, slippage = 0. **Validates: Req 5.5**
    - **Property 8: Missing close prices prevent PnL update** — For any cycle and close_prices dict missing required symbols, PnL fields remain NULL in the database. **Validates: Req 5.8**
    - **Property 10: Theoretical PnL for BUY and SELL is directionally correct** — BUY with close > limit → positive PnL. SELL with limit > close → positive PnL. **Validates: Req 5.2**
    - Each property as a separate `@settings(max_examples=100)` Hypothesis test.
    - _Requirements: Req 5.2, 5.3, 5.5, 5.8, 5.11, 12.1, 12.2, 12.3_
    - **Requirement Trace**: Req 5.2, 5.3, 5.5, 5.8, 5.11, 12.1, 12.2, 12.3
    - **Files Modified**: `tests/unit/execution/test_theoretical_monitor_properties.py` (extend)
    - **Dependencies**: Tasks 5.1-5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_theoretical_monitor_properties.py -v --tb=short -k "pnl or decimal or slippage or missing or directional"`
    - **Estimated Complexity**: High

- [x] 6. Checkpoint — Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/theoretical_monitor.py` (zero violations), `pytest tests/unit/execution/test_theoretical_monitor.py tests/unit/execution/test_theoretical_monitor_properties.py -x --tb=short` (zero failures).

- [x] 7. Layer 4 — Integration hooks (depends on Layer 2, modifies 3 existing classes)
  - [x] 7.1 Modify `StrategyDispatcher` to generate cycle IDs and call monitor in `src/execution/dispatcher.py`
    - Add `theoretical_monitor: Any | None = None` optional parameter to `StrategyDispatcher.__init__()` constructor. Store as `self._theoretical_monitor`.
    - In `_dispatch_bar()` Step 16 (after all pre-submission gates pass, before `submit_signal()`): generate `rebalance_id = uuid.uuid4().hex` (import `uuid`).
    - Call `self._theoretical_monitor.register_cycle(rebalance_id=rebalance_id, strategy_name=active.name, strategy_type="single_symbol", target_json=validated.model_dump_json())` wrapped in `try/except Exception` — log ERROR with `[STRATEGY.EXEC]` domain and proceed if monitor fails (Req 13.6).
    - Pass the generated `rebalance_id` to the existing `submit_signal()` call via `rebalance_id=rebalance_id`.
    - After `submit_signal()` returns, call `self._theoretical_monitor.capture_orders_from_audit(rebalance_id)` wrapped in the same exception-safe pattern.
    - If monitor is None, skip all monitoring calls (Req 13.4). Log one DEBUG message at `__init__` if monitor is None (Req 11.4).
    - _Requirements: Req 1.1, 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 11.4_
    - **Requirement Trace**: Req 1.1, 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 11.4
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Tasks 3.1-3.3 must be complete (monitor class exists with register_cycle, capture_orders_from_audit)
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Medium

  - [x] 7.2 Modify `UniverseRebalanceScheduler` to call monitor in `src/execution/universe_scheduler.py`
    - Add `theoretical_monitor: Any | None = None` keyword-only parameter to `UniverseRebalanceScheduler.__init__()` constructor. Store as `self._theoretical_monitor`.
    - In `_run_rebalance_cycle()`, after delta orders are computed and non-empty, BEFORE `_submit_rebalance_orders()`: call `self._theoretical_monitor.register_cycle(rebalance_id=rebalance_id, strategy_name=name, strategy_type="universe", target_json=portfolio_target.model_dump_json())` wrapped in `try/except Exception` — log ERROR with `[ORDER.MGMT]` domain (Req 14.5).
    - After `_submit_rebalance_orders()` returns: call `self._theoretical_monitor.capture_orders_from_audit(rebalance_id)` wrapped in exception-safe pattern (Req 14.5).
    - Cycles with zero delta orders are NOT registered (Req 14.1).
    - If monitor is None, skip all monitoring calls. Log one DEBUG message at `__init__` (Req 14.3, 11.4).
    - _Requirements: Req 1.3, 14.1, 14.2, 14.3, 14.4, 14.5, 11.4_
    - **Requirement Trace**: Req 1.3, 14.1, 14.2, 14.3, 14.4, 14.5, 11.4
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Tasks 3.1-3.3 must be complete (monitor class exists with register_cycle, capture_orders_from_audit)
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: Medium

  - [x] 7.3 Modify `ExecutionManager` to call monitor fill tracking in `src/execution/execution.py`
    - Add `theoretical_monitor: Any | None = None` optional parameter to `ExecutionManager.__init__()` constructor. Store as `self._theoretical_monitor`.
    - In `on_order_status()`, after Step 2 (audit row UPDATE) and before Step 3 (fill processing): look up `rebalance_id` from `order_audit WHERE order_id = ?` using the existing audit DB connection.
    - If `rebalance_id` is non-NULL, call `self._theoretical_monitor.update_fills(rebalance_id)` wrapped in `try/except Exception` — log WARNING with `[ORDER.MGMT]` domain and continue (Req 11.1). The audit DB SELECT is also wrapped in `try/except sqlite3.Error` — silent pass on failure.
    - If monitor is None, skip the hook entirely.
    - _Requirements: Req 3.1, 3.2, 3.3, 4.1-4.4, 11.1, 11.3_
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 4.1, 4.2, 4.3, 4.4, 11.1, 11.3
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 3.4 must be complete (monitor class exists with update_fills)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x]* 7.4 Write unit tests for integration hooks
    - Test `StrategyDispatcher`: mock monitor injected, trigger `_dispatch_bar()` with a non-flat signal → verify `register_cycle()` called with `strategy_type="single_symbol"` and a 32-char hex rebalance_id, `capture_orders_from_audit()` called with same id, `submit_signal()` called with same `rebalance_id`. Test with `theoretical_monitor=None` → no exception, submission proceeds unchanged. Test monitor exception → ERROR logged, submission proceeds.
    - Test `UniverseRebalanceScheduler`: mock monitor injected, trigger rebalance with non-empty deltas → verify `register_cycle()` called with `strategy_type="universe"` BEFORE submission, `capture_orders_from_audit()` called AFTER. Test zero deltas → `register_cycle()` NOT called. Test `theoretical_monitor=None` → no exception. Test monitor exception → ERROR logged, rebalance continues.
    - Test `ExecutionManager`: pre-populate `order_audit` with a row tagged with `rebalance_id`. Call `on_order_status()` with matching order → verify `update_fills()` called with correct rebalance_id. Test with NULL rebalance_id → `update_fills()` NOT called. Test `theoretical_monitor=None` → no exception. Test monitor exception → WARNING logged, fill processing continues.
    - _Requirements: Req 11.4, 13.1-13.6, 14.1-14.5_
    - **Requirement Trace**: Req 11.4, 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 14.1, 14.2, 14.3, 14.4, 14.5
    - **Files Modified**: `tests/unit/execution/test_monitor_integration.py`
    - **Dependencies**: Tasks 7.1-7.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_monitor_integration.py -v --tb=short`
    - **Estimated Complexity**: High

- [x] 8. Checkpoint — Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/dispatcher.py src/execution/universe_scheduler.py src/execution/execution.py` (zero violations), `pytest tests/unit/execution/test_monitor_integration.py tests/unit/execution/test_dispatcher.py tests/unit/execution/test_execution.py tests/unit/execution/test_scheduler_lifecycle.py -x --tb=short` (zero failures — zero regressions on existing tests).

- [x] 9. Layer 5 — CLI `execution-report` subcommand and auto-repair
  - [x] 9.1 Add `execution-report` subparser to `_build_parser()` in `src/cli/research/commands.py`
    - Add `execution-report` subcommand with arguments: `--strategy` (str, optional), `--start` (str, optional YYYYMMDD), `--end` (str, optional YYYYMMDD), `--summary` (store_true), `--finalize` (store_true), `--date` (str, optional YYYYMMDD required with --finalize).
    - Wire to a new `_cmd_execution_report(args, config) -> int` handler function (placeholder returning 0).
    - _Requirements: Req 9.1_
    - **Requirement Trace**: Req 9.1
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: None (leaf addition to existing parser)
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Low

  - [x] 9.2 Implement `_cmd_execution_report()` report mode in `src/cli/research/commands.py`
    - Open `live_state.sqlite` via `sqlite3.connect()` in read-only mode (`PRAGMA query_only = ON`). Resolve DB path from `SystemConfig.storage.live_state_db`.
    - Build parameterized SELECT with `?` placeholders for `--strategy`, `--start`, `--end` filters (Req 9.10, 16.6). NEVER use string concatenation with user inputs.
    - Parse `submitted_orders_json` and `actual_fills_json` with `json.loads()`. On `json.JSONDecodeError`, log WARNING with rebalance_id and display placeholders (Req 9.11).
    - Format as aligned table to stdout: date, strategy, strategy_type, order count, fill count, theoretical PnL, actual PnL, slippage (bps), status. Unfinalized cycles show `"—"` for PnL fields (Req 9.2). Sort by date ASC, strategy name ASC.
    - If `--start` or `--end` does not match YYYYMMDD format, exit code 1 with error (Req 9.8). If DB not found, exit code 1 (Req 9.9). Zero matching rows → info message, exit 0 (Req 9.7).
    - Handler does NOT import from `src/execution/` (Req 9.6, 16.4).
    - _Requirements: Req 9.1, 9.2, 9.4, 9.5, 9.6, 9.7, 9.8, 9.9, 9.10, 9.11, 16.4, 16.6_
    - **Requirement Trace**: Req 9.1, 9.2, 9.4, 9.5, 9.6, 9.7, 9.8, 9.9, 9.10, 9.11, 16.4, 16.6
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Medium

  - [x] 9.3 Implement `_cmd_execution_report()` summary mode in `src/cli/research/commands.py`
    - When `--summary` is passed, compute aggregate statistics from the filtered rows: total cycles, pending/complete/partial/aborted counts, total theoretical PnL, total actual PnL (summed from non-NULL rows), mean slippage BPS, median slippage BPS (computed in Python from non-NULL values), fill rate = count(complete) / count(complete + partial + aborted), count of unfinalized cycles excluded from slippage stats.
    - Format as a structured summary block to stdout (Req 9.3).
    - _Requirements: Req 9.3_
    - **Requirement Trace**: Req 9.3
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Medium

  - [x] 9.4 Implement `_cmd_execution_report()` finalize mode in `src/cli/research/commands.py`
    - Validate `--finalize` requires `--date`, format matches YYYYMMDD, date is not in the future. Exit code 1 on validation failure (Req 7.1).
    - Auto-detect symbols: union of (a) non-zero `strategy_positions.quantity` and (b) symbols from `submitted_orders_json` in pending/partial cycles for the target date (Req 7.2, 15.1). If union empty → log INFO, exit 0.
    - Attempt TWS via `ResearchClient.connect()`. On success: `reqHistoricalData("1 day")` per symbol with 11-second pacing. On per-symbol IBKR error: fall back to ParquetStore for that symbol (Req 7.3). If `connect()` fails entirely: all symbols from ParquetStore (Req 7.4).
    - ParquetStore staleness check: compare most recent bar timestamp against finalize date. If older than one trading day → `price_source = "parquet_stale"`, set `first_stale_at` to current UTC ISO 8601 (Req 7.5).
    - Instantiate `TheoreticalPerformanceMonitor(state_db_path)` locally (this is the one import from `src/execution/` permitted in finalize mode — docstring documents this architectural choice). Call `finalize_cycle_pnl()` for each pending cycle.
    - Log summary: date, total symbols, counts per price_source tag (Req 7.8). Re-finalization overwrites (Req 7.9).
    - _Requirements: Req 7.1-7.9, 15.1, 15.2_
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9, 15.1, 15.2
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Tasks 5.1, 9.2 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: High

  - [x] 9.5 Implement `_auto_repair_stale_cycles()` in `src/cli/research/commands.py`
    - Implement `_auto_repair_stale_cycles(config: SystemConfig) -> None` called after `_cmd_update()` completes.
    - Instantiate `TheoreticalPerformanceMonitor(state_db_path)`. Call `get_stale_cycles()`.
    - For each stale row: extract symbols from `submitted_orders_json`, fetch close prices from ParquetStore for the cycle's original `timestamp` date (not current date) (Req 8.2).
    - If fresh data available: call `finalize_cycle_pnl()` with `price_source="parquet"`. THE `first_stale_at` column is preserved permanently even after successful repair — it is a forensic record of which cycles were historically problematic. Do NOT clear it to NULL (first_stale_at retained as permanent record per Req 8 AC3).
    - If data not available for the cycle's date: leave unchanged, log INFO (Req 8.4, 8.6).
    - Log INFO per corrected row with rebalance_id, old vs new PnL (Req 8.5).
    - Wire the call into `_cmd_update()` return path (after data update succeeds).
    - _Requirements: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 18.3_
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 18.3
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Tasks 5.1, 5.3 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: High

  - [x]* 9.6 Write unit tests for CLI and property tests for Properties 11, 13
    - Test parser: `execution-report` recognized, `--finalize` without `--date` exits with error, `--date` with future date exits with error, `--date` with invalid format exits with error (Req 7.1, 9.8).
    - Test report mode: pre-populate temp `live_state.sqlite` with known rows, invoke handler, assert stdout table format, column order, sort order. Test `--strategy` filter, `--start`/`--end` filter. Test zero rows → info message. Test malformed JSON → WARNING logged, placeholder values displayed.
    - Test summary mode: pre-populate with known data, invoke with `--summary`, assert aggregate stats are correct (mean, median slippage, fill rate, excluded count).
    - Test finalize mode: mock `ResearchClient`, mock `ParquetStore`. Test TWS success path, TWS failure → ParquetStore fallback, staleness detection.
    - Test auto-repair: pre-populate stale rows, mock ParquetStore with fresh data. Verify PnL recomputed, `price_source` changed to `"parquet"`, `first_stale_at` preserved. Test missing data → row unchanged.
    - Test DB not found → exit code 1 (Req 9.9).
    - **Property 11: Auto-repair preserves first_stale_at timestamp** — For any stale cycle successfully repaired, `first_stale_at` retains its original value while `price_source` changes to `"parquet"`. **Validates: Req 8.3**
    - **Property 13: CLI parameterized queries prevent SQL injection** — For any `--strategy`, `--start`, `--end` arguments containing SQL metacharacters, the query executes safely without injection. **Validates: Req 9.10, 16.6**
    - _Requirements: Req 7.1, 8.3, 8.4, 9.2, 9.3, 9.7, 9.8, 9.9, 9.10, 9.11, 16.6_
    - **Requirement Trace**: Req 7.1, 8.3, 8.4, 9.2, 9.3, 9.7, 9.8, 9.9, 9.10, 9.11, 16.6
    - **Files Modified**: `tests/unit/cli/test_execution_report.py`
    - **Dependencies**: Tasks 9.1-9.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/cli/test_execution_report.py -v --tb=short`
    - **Estimated Complexity**: High

- [x] 10. Checkpoint — Verify Layer 5
  - Ensure all checks pass: `ruff check src/cli/research/commands.py` (zero violations), `pytest tests/unit/cli/test_execution_report.py -x --tb=short` (zero failures), `pytest tests/unit/cli/ -x --tb=short` (zero regressions on existing CLI tests).

- [x] 11. Layer 6 — Package exports and full verification gate
  - [x] 11.1 Update `src/execution/__init__.py` with `TheoreticalPerformanceMonitor` export
    - Add `from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor` import.
    - Add `"TheoreticalPerformanceMonitor"` to the `__all__` list in alphabetical order (between `"StrategyDispatcher"` and `"TickBasedEquityProvider"`).
    - _Requirements: Req 16.5_
    - **Requirement Trace**: Req 16.5
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Task 3.1 must be complete (module exists)
    - **Testing Criteria**: `ruff check src/execution/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 11.2 Write import verification test
    - Test `from src.execution import TheoreticalPerformanceMonitor` succeeds.
    - Test `TheoreticalPerformanceMonitor` is in `src.execution.__all__`.
    - Test `__all__` remains alphabetically sorted.
    - _Requirements: Req 16.5_
    - **Requirement Trace**: Req 16.5
    - **Files Modified**: `tests/unit/execution/test_theoretical_monitor.py` (extend)
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_theoretical_monitor.py -v -k "import or all" --tb=short`
    - **Estimated Complexity**: Low

  - [x] 11.3 Full verification gate — complete test suite, ruff, coverage check
    - Run full ruff linting: `ruff check src/execution/theoretical_monitor.py src/execution/state.py src/execution/dispatcher.py src/execution/universe_scheduler.py src/execution/execution.py src/execution/__init__.py src/cli/research/commands.py`
    - Run all Feature 8.4 tests: `pytest tests/unit/execution/test_theoretical_monitor.py tests/unit/execution/test_theoretical_monitor_properties.py tests/unit/execution/test_monitor_integration.py tests/unit/cli/test_execution_report.py -v --tb=short`
    - Run regression tests on all modified modules: `pytest tests/unit/execution/ tests/unit/cli/ -x --tb=short`
    - Verify zero import cycles: `lint-imports`
    - _Requirements: Req 16.1, 16.2 (architecture constraints verified by passing tests)_
    - **Requirement Trace**: Req 16.1, 16.2, 16.5
    - **Files Modified**: None (verification only)
    - **Dependencies**: All prior tasks must be complete
    - **Testing Criteria**: All commands above exit with zero status
    - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP.
- Each task references specific requirements for traceability. All 18 requirements from `requirements.md` are covered.
- Checkpoints ensure incremental validation — each layer is verified before the next begins.
- Property tests validate 13 universal correctness properties from `design.md` using Hypothesis with `@settings(max_examples=100)`.
- Unit tests validate specific examples, edge cases, and error handling paths.
- The monitor's non-blocking contract (Req 11) is a cross-cutting concern verified in every layer's tests.
- Req 18 (Logging Standards) is cross-cutting — every implementation task includes domain-tagged logging via `[ORDER.MGMT]`.
- The CLI finalize mode is the one exception to the "no `src/execution/` imports in CLI" rule — it imports `TheoreticalPerformanceMonitor` for Decimal PnL computation to avoid logic duplication. The handler docstring documents this choice.
- The monitor opens its own independent WAL-mode SQLite connection (separate from `StatePersistence`). Both connections can coexist via SQLite WAL mode.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "3.1"] },
    { "id": 2, "tasks": ["3.2"] },
    { "id": 3, "tasks": ["3.3"] },
    { "id": 4, "tasks": ["3.4"] },
    { "id": 5, "tasks": ["3.5"] },
    { "id": 6, "tasks": ["3.6", "3.7"] },
    { "id": 7, "tasks": ["5.1"] },
    { "id": 8, "tasks": ["5.2"] },
    { "id": 9, "tasks": ["5.3"] },
    { "id": 10, "tasks": ["5.4", "5.5", "7.1", "7.2", "7.3"] },
    { "id": 11, "tasks": ["7.4"] },
    { "id": 12, "tasks": ["9.1"] },
    { "id": 13, "tasks": ["9.2"] },
    { "id": 14, "tasks": ["9.3"] },
    { "id": 15, "tasks": ["9.4"] },
    { "id": 16, "tasks": ["9.5"] },
    { "id": 17, "tasks": ["9.6"] },
    { "id": 18, "tasks": ["11.1"] },
    { "id": 19, "tasks": ["11.2"] },
    { "id": 20, "tasks": ["11.3"] }
  ]
}
```
