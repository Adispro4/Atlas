# Implementation Plan: Virtual Ledger & State Persistence (Feature 4.5)

## Overview

Layered implementation of the SQLite persistence adapter beneath the in-memory `VirtualLedger` (built in Feature 4.4) and the strategy lifecycle state machine. Layer 0 adds leaf exceptions (`StateError`, `StateTransitionError`, `StateCorruptionError`) to `src/core/errors.py` and extends `StorageConfig` with `heartbeat_interval_sec` and `max_backup_count` fields. Layer 1 extends `VirtualLedger` in `src/execution/execution.py` with `restore_position()` for startup rehydration, creating synthetic FIFO lots from persisted average entry prices. Layer 2 creates `src/execution/state.py` with `StatePersistence.__init__()`, `__aenter__()`, `__aexit__()` — database opening, WAL/NORMAL pragmas, integrity check with corruption recovery, all 5 table DDLs (`strategy_positions`, `strategy_trades`, `strategy_state`, `risk_events`, `session_state`), and session state singleton upsert. Layer 3 implements position persistence (`persist_position()`, `persist_trade()`, `persist_fill()`) with atomic transactions and Decimal-REAL boundary conversions. Layer 4 implements `rehydrate_positions()` and the query interface (`get_all_positions()`, `get_positions_by_symbol()`, `get_position_summary()`, `get_trades()`, `get_risk_events()`). Layer 5 implements the strategy lifecycle state machine (`register_strategy()`, `transition_state()`, `get_state()`, `get_all_states()`) with valid transition enforcement, isolation counter auto-disable at 3, audit DB dual-write, and `activated_at` first-activation tracking. Layer 6 implements the `risk_events` table writer replacing the `_write_risk_event()` stub. Layer 7 implements session state tracking (startup upsert, heartbeat update, clean shutdown marker). Layer 8 implements `create_backup()` with FIFO rotation and corruption recovery in `__aenter__()`. Layer 9 implements the heartbeat timer (`start_heartbeat()`, `stop_heartbeat()`) with `asyncio.to_thread()` batch persist, consecutive failure escalation, and final flush on cancellation. Layer 10 wires `StatePersistence` into `ExecutionManager` and `live.py`, replacing the `_write_risk_event()` stub and connecting persistence calls in the fill processing path. Property-based tests (Hypothesis) validate all 20 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf exceptions and config extensions (no internal dependencies)
  - [x] 1.1 Add `StateError`, `StateTransitionError`, `StateCorruptionError` to `src/core/errors.py`
    - Add `StateError(Exception)` with `__init__(self, message: str)` storing `self.message` and calling `super().__init__(message)`. Same pattern as existing `ConfigurationError`.
    - Add `StateTransitionError(StateError)` with `__init__(self, message: str)` calling `super().__init__(message)`.
    - Add `StateCorruptionError(StateError)` with `__init__(self, message: str)` calling `super().__init__(message)`.
    - Add all three to the module-level `__all__` list in alphabetical order.
    - Do NOT add to `src/core/__init__.py` `__all__` unless they will be imported as `from src.core import X` by external consumers (per architecture.md section 9 / R-03). Since `src/execution/state.py` will import directly from `src.core.errors`, package-level re-export is not required.
    - _Requirements: 1.7, 5.3, 9.1, 9.5_
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `heartbeat_interval_sec` and `max_backup_count` to `StorageConfig` in `src/core/config.py`
    - Add `heartbeat_interval_sec: int = Field(default=30, ge=5, le=300)` to `StorageConfig`.
    - Add `max_backup_count: int = Field(default=5, ge=1)` to `StorageConfig`.
    - Both use Pydantic `Field(ge=..., le=...)` validators. Out-of-range values trigger Pydantic `ValidationError` at startup (fail-fast before any socket).
    - _Requirements: 3.1, 8.4_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf config model)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x]* 1.3 Write unit tests for new exceptions and config validation
    - Test `StateError` construction with message, verify `e.message` attribute and `str(e)`.
    - Test `StateTransitionError` is subclass of `StateError`.
    - Test `StateCorruptionError` is subclass of `StateError`.
    - Test `StorageConfig` accepts `heartbeat_interval_sec=30` (default), `=5` (min), `=300` (max).
    - Test `StorageConfig` rejects `heartbeat_interval_sec=4` and `=301` with `ValidationError`.
    - Test `StorageConfig` accepts `max_backup_count=5` (default), `=1` (min).
    - Test `StorageConfig` rejects `max_backup_count=0` with `ValidationError`.
    - _Requirements: 1.7, 3.1, 8.4, NFR-4_
    - **Files Modified**: `tests/unit/core/test_errors.py`, `tests/unit/core/test_config.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_errors.py tests/unit/core/test_config.py -v -k "state_error or state_transition or state_corruption or heartbeat_interval or max_backup"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/errors.py src/core/config.py` (zero violations), `pytest tests/unit/core/ -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — VirtualLedger.restore_position() (extend existing class)
  - [x] 3.1 Add `restore_position(position: VirtualPosition) -> None` to `VirtualLedger` in `execution.py`
    - Add a new public method `restore_position(self, position: VirtualPosition) -> None` to the `VirtualLedger` class.
    - Inject the `VirtualPosition` into `self._positions[position.strategy_name][position.symbol]` — create the nested dicts if absent.
    - Create a single synthetic `_FillLot` in `self._fill_lots[position.strategy_name][position.symbol]` with `price=position.avg_entry_price` and `remaining=abs(position.quantity)`, wrapped in a `deque`.
    - Do NOT trigger any persistence operations — this IS the rehydration path.
    - Used exclusively by `StatePersistence.rehydrate_positions()` during startup.
    - _Requirements: 4.3, 4.5_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: None (extends existing class)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x]* 3.2 Write unit tests for `restore_position()`
    - Test restoring a LONG position: verify `get_position()` returns the injected `VirtualPosition` with matching fields.
    - Test restoring a SHORT position: verify `side="SHORT"`, quantity negative, lot created with `remaining=abs(quantity)`.
    - Test synthetic FIFO lot: verify `_fill_lots[strategy][symbol]` contains exactly one lot with `price == avg_entry_price` and `remaining == abs(quantity)`.
    - Test restoring multiple positions for the same strategy (different symbols): verify both are accessible.
    - Test restoring positions for different strategies: verify per-strategy isolation.
    - Test that `get_all_positions()` includes restored positions.
    - Test subsequent `on_fill()` after restore computes correct FIFO cost basis against the synthetic lot.
    - _Requirements: 4.3, 4.5_
    - **Files Modified**: `tests/unit/execution/test_virtual_ledger.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_virtual_ledger.py -v -k "restore"`
    - **Estimated Complexity**: Medium

  - [x]* 3.3 Write property test for FIFO lot reconstruction on rehydration (Property 6)
    - **Property 6: FIFO Lot Reconstruction on Rehydration** — for any rehydrated position with non-zero quantity, the `VirtualLedger`'s internal FIFO lot deque for that strategy+symbol SHALL contain exactly one synthetic lot with `price == avg_entry_price` and `remaining == abs(quantity)`.
    - Generate random `VirtualPosition` instances with non-zero quantity via Hypothesis. Call `restore_position()` on a fresh `VirtualLedger`. Assert the lot deque has exactly one entry with matching `price` and `remaining`.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 6: FIFO Lot Reconstruction on Rehydration`
    - **Validates: Requirement 4.5**
    - _Requirements: 4.5_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/execution.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions).

- [x] 5. Layer 2 — StatePersistence core: init, DDL, connection management
  - [x] 5.1 Create `src/execution/state.py` with `StatePersistence` class skeleton and initialization
    - Create `src/execution/state.py` with module docstring, imports (`sqlite3`, `pathlib`, `logging`, `asyncio`, `datetime`, `decimal`, `collections.deque`).
    - Add module-level `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}`.
    - Implement `StatePersistence.__init__(self, context: LiveContext, ledger: VirtualLedger)`:
      - Extract `config`, `state_db_path`, `audit_db_path` from `context`.
      - If `state_db_path is None`, raise `StateError("State database path is not configured")`.
      - If `audit_db_path is None`, log WARNING with `[ORDER.MGMT]` and set `self._audit_enabled = False`.
      - Store `self._ledger`, `self._config`, `self._state_db_path`, `self._audit_db_path`, `self._trading_mode`.
      - Initialize `self._conn: sqlite3.Connection | None = None`, `self._heartbeat_task: asyncio.Task | None = None`, `self._consecutive_heartbeat_failures: int = 0`, `self._last_backup_second: str = ""`.
    - Implement `async def __aenter__(self) -> StatePersistence`:
      - Step 1: Create parent directories via `self._state_db_path.parent.mkdir(parents=True, exist_ok=True)`.
      - Step 2: Open `sqlite3.connect(str(self._state_db_path))`.
      - Step 3: Set `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`. Verify journal mode by querying `PRAGMA journal_mode` — log WARNING if not `"wal"`.
      - Step 4: Run `PRAGMA integrity_check`. If result != `"ok"`, invoke corruption recovery (implemented in Layer 8 — initially raise `StateCorruptionError` as placeholder, replaced in Task 17.2).
      - Step 5: Create all 5 tables via `CREATE TABLE IF NOT EXISTS` (exact DDL from design.md sections 6.1-6.5) plus the `strategy_transitions` table in audit DB (section 6.6).
      - Step 6: Upsert session_state singleton row: `INSERT OR REPLACE INTO session_state (id, session_dirty, process_start_time, last_heartbeat_time, trading_mode, active_strategy_count) VALUES (1, 1, ?, ?, ?, 0)`. If upsert fails, log CRITICAL, write incident journal to `logs/incidents/`, call `sys.exit(1)`.
      - Return `self`.
    - Implement `async def __aexit__(self, exc_type, exc_val, exc_tb) -> None`:
      - Close `self._conn` if not None. Set to None.
    - Catch `sqlite3.OperationalError` and `OSError` during connection opening — log CRITICAL with `[ORDER.MGMT]` and raise `StateError`.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 7.1, 7.2, 9.1, 11.1_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Tasks 1.1, 1.2, 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: High

  - [x]* 5.2 Write unit tests for StatePersistence init, context manager, and DDL
    - Test `__aenter__()` creates `live_state.sqlite` at `tmp_path`, verify all 5 tables exist via `SELECT name FROM sqlite_master WHERE type='table'`.
    - Test WAL pragma is set: query `PRAGMA journal_mode` returns `"wal"`.
    - Test `synchronous=NORMAL` is set: query `PRAGMA synchronous` returns `1`.
    - Test `__aexit__()` closes the connection (subsequent query raises `ProgrammingError`).
    - Test `StateError` raised when `state_db_path is None`.
    - Test WARNING logged when `audit_db_path is None`.
    - Test parent directory creation: pass a `state_db_path` with non-existent parent — verify directory created.
    - Test connection failure (use an invalid path) raises `StateError`.
    - Test session_state singleton row created with `session_dirty=1` after `__aenter__()`.
    - Test table creation idempotence: call `__aenter__()` twice on the same database — no error, no data loss.
    - Test strategy_transitions table created in audit DB when `audit_db_path` is set.
    - Use `tmp_path` fixture for all SQLite databases.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 7.1, 7.2, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "init or context_manager or ddl or wal or session_state_startup"`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write property test for table creation idempotence (Property 16)
    - **Property 16: Table Creation Idempotence** — for any valid `state_db_path`, initializing `StatePersistence` twice against the same database SHALL produce identical table schemas. No data loss, no duplicate tables, no errors.
    - Create a `StatePersistence` instance, enter context, insert some data into each table, exit. Re-enter context on the same file. Assert all previously inserted data is intact and table schemas are unchanged.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 16: Table Creation Idempotence`
    - **Validates: Requirement 1.4**
    - _Requirements: 1.4_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_16"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 7. Layer 3 — Position persistence and trade recording
  - [x] 7.1 Implement `persist_position()`, `persist_trade()`, and `persist_fill()` in `StatePersistence`
    - Implement `persist_position(self, position: VirtualPosition) -> None`:
      - `INSERT OR REPLACE INTO strategy_positions` keyed on `UNIQUE(strategy_name, symbol)`.
      - Convert `Decimal` fields to `float()` at the write boundary: `quantity`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl`.
      - Store `entry_time` and `last_update_time` as ISO 8601 UTC TEXT via `.isoformat()`.
      - Synchronous — called from asyncio thread. Single-statement commit.
    - Implement `persist_trade(self, *, strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, commission=Decimal("0"), realized_pnl_delta=Decimal("0")) -> None`:
      - `INSERT INTO strategy_trades` with auto-incrementing id.
      - `quantity` is unsigned absolute value (sign captured by `side` column).
      - Convert `Decimal` fields to `float()` at write boundary.
      - Synchronous — single-statement commit.
    - Implement `persist_fill(self, position, *, trade_time, side, fill_qty, fill_price, perm_id, commission=Decimal("0"), realized_pnl_delta=Decimal("0")) -> None`:
      - Atomic transaction: `persist_position()` + `persist_trade()` within a single `BEGIN`/`COMMIT`. On failure, `ROLLBACK`.
      - After successful commit, call `self.create_backup()` (backup implemented in Layer 8 — add placeholder no-op initially, replaced in Task 17.1).
      - Catches `sqlite3.Error`: log CRITICAL with `[ORDER.MGMT]`, do NOT re-raise (in-memory ledger remains authoritative for SQLite failures). Non-SQLite exceptions propagate normally.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x]* 7.2 Write unit tests for position persistence and trade recording
    - Test `persist_position()` writes a row to `strategy_positions`: verify all columns match the input `VirtualPosition`.
    - Test `persist_position()` with `INSERT OR REPLACE` — second call with same `strategy_name`+`symbol` updates the row, not duplicates.
    - Test Decimal-to-float conversion at write boundary: `Decimal("100.005")` stored as `REAL`, read back as `100.005`.
    - Test timestamp stored as ISO 8601 UTC TEXT string.
    - Test `persist_trade()` inserts a row into `strategy_trades` with auto-incrementing id.
    - Test `persist_trade()` `quantity` is unsigned absolute value.
    - Test `persist_fill()` atomic: both position and trade committed in single transaction.
    - Test `persist_fill()` atomic rollback: simulate `sqlite3.Error` after position write — verify neither position nor trade is committed.
    - Test `persist_fill()` on `sqlite3.Error`: CRITICAL logged, exception NOT raised, in-memory ledger unaffected.
    - Test non-SQLite exception (e.g., `TypeError`) in `persist_fill()` propagates normally.
    - Use `tmp_path` fixture for SQLite databases.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "persist_position or persist_trade or persist_fill"`
    - **Estimated Complexity**: Medium

  - [x]* 7.3 Write property test for Decimal storage round-trip precision (Property 1)
    - **Property 1: Decimal Storage Round-Trip Precision** — for any `decimal.Decimal` value representing a reasonable trading price or position quantity (within the range [1e-8, 1e12]), converting to `float` for SQLite storage and then converting back via `to_execution_decimal()` SHALL produce a value equal to the original when both are rendered via `str()`.
    - Generate random `Decimal` values within [1e-8, 1e12] via Hypothesis. Write to SQLite as `float()`, read back, convert via `to_execution_decimal()`. Assert `str(original) == str(round_tripped)`.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 1: Decimal Storage Round-Trip Precision`
    - **Validates: Requirements 2.2, 4.2, 10.6**
    - _Requirements: 2.2, 4.2, 10.6_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_1"`
    - **Estimated Complexity**: Medium

  - [x]* 7.4 Write property test for position persistence round-trip (Property 2)
    - **Property 2: Position Persistence Round-Trip** — for any valid `VirtualPosition` with non-zero quantity, persisting it to `strategy_positions` via `persist_position()` and then reading it back via `get_all_positions()` SHALL produce a `VirtualPosition` whose `strategy_name`, `symbol`, `side`, `perm_id`, `entry_time`, and `last_update_time` are identical, and whose monetary fields (`quantity`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl`) are equal when compared via their `str()` representations.
    - Generate random `VirtualPosition` instances with non-zero quantity via Hypothesis. Persist, read back, assert field-level equality with `str()` comparison for monetary fields.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 2: Position Persistence Round-Trip`
    - **Validates: Requirements 2.1, 10.1**
    - _Requirements: 2.1, 10.1_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Tasks 7.1, 9.2 must be complete (needs `get_all_positions()` from Layer 4)
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 7.5 Write property test for atomic fill persistence (Property 3)
    - **Property 3: Atomic Fill Persistence** — for any fill event, calling `persist_fill()` SHALL either commit both a `strategy_positions` update AND a `strategy_trades` insert in a single transaction, or commit neither. The trade count SHALL increase by exactly 1 on each successful `persist_fill()` call.
    - Generate random fill events via Hypothesis. Call `persist_fill()` N times. Assert `strategy_trades` row count equals N. Inject a `sqlite3.Error` mid-transaction and verify both tables are unchanged (rollback).
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 3: Atomic Fill Persistence`
    - **Validates: Requirements 2.3, 2.4, 2.5**
    - _Requirements: 2.3, 2.4, 2.5_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 7.6 Write property test for trade history append-only (Property 4)
    - **Property 4: Trade History Append-Only** — for any sequence of N calls to `persist_fill()`, the `strategy_trades` table SHALL contain exactly N rows, each with a unique auto-incrementing `id`. No public method on `StatePersistence` SHALL delete or modify existing `strategy_trades` rows.
    - Generate random sequences of fills via Hypothesis (1 to 20 fills). Execute all. Assert row count equals N. Assert all ids are unique and monotonically increasing.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 4: Trade History Append-Only`
    - **Validates: Requirements 2.5, 6.4**
    - _Requirements: 2.5, 6.4_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_4"`
    - **Estimated Complexity**: Medium

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 9. Layer 4 — Rehydration and query interface
  - [x] 9.1 Implement `rehydrate_positions()` in `StatePersistence`
    - Implement `rehydrate_positions(self, ledger: VirtualLedger) -> int`:
      - `SELECT * FROM strategy_positions WHERE ABS(quantity) > 0`.
      - For each row, convert monetary REAL columns (`quantity`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl`) to `Decimal` via `to_execution_decimal()`.
      - Set `unrealized_pnl = Decimal("0")` regardless of persisted value (mark-to-market requires live prices).
      - Reconstruct `VirtualPosition` from the row.
      - Call `ledger.restore_position(position)` for each valid row.
      - On `PrecisionError` for any column value: log WARNING with `[ORDER.MGMT]` identifying strategy, symbol, and offending column. Skip that row, continue with remaining rows.
      - On `sqlite3.Error`: raise `StateError` (process cannot start without position integrity).
      - Log INFO with `[ORDER.MGMT]` reporting count of positions loaded and count of distinct strategies.
      - Return count of positions loaded.
    - Empty table or zero-quantity-only rows: succeed with zero positions loaded, log INFO.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Tasks 5.1, 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Implement query methods in `StatePersistence`
    - Implement `get_all_positions(self) -> dict[str, dict[str, VirtualPosition]]`:
      - `SELECT * FROM strategy_positions WHERE ABS(quantity) > 0`.
      - Convert monetary REAL columns to `Decimal` via `to_execution_decimal()`.
      - Group by `strategy_name` then `symbol`. Return nested dict.
    - Implement `get_positions_by_symbol(self, symbol: str) -> list[VirtualPosition]`:
      - `SELECT * FROM strategy_positions WHERE symbol = ? AND ABS(quantity) > 0`.
      - Convert monetary columns. Return list. Empty list if no matches.
    - Implement `get_position_summary(self) -> dict[str, object]`:
      - Return `position_count` (non-FLAT), `strategy_count` (distinct strategies with non-FLAT), `total_notional` (always `None` until Feature 5.4), `per_strategy_realized_pnl` (dict mapping strategy name to Decimal).
    - Implement `get_trades(self, strategy_name=None, symbol=None, limit=100) -> list[dict]`:
      - Filter by optional `strategy_name` and `symbol`. Order by `trade_time DESC`. Cap at `limit` (1 <= limit <= 10000).
      - Convert monetary REAL columns (`quantity`, `fill_price`, `commission`, `realized_pnl_delta`) to `Decimal`.
    - Implement `get_risk_events(self, strategy_name=None, limit=100) -> list[dict]`:
      - Filter by optional `strategy_name`. Order by `timestamp DESC`. Cap at `limit` (1 <= limit <= 10000).
      - Return empty list if no matches.
    - All query methods are synchronous, called from the asyncio thread.
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.3 Write unit tests for rehydration
    - Test empty database: `rehydrate_positions()` returns 0, ledger has no positions.
    - Test multiple positions: insert 3 rows (2 strategies, 3 symbols), rehydrate into fresh ledger. Verify all 3 positions accessible via `ledger.get_position()`.
    - Test zero-quantity filtering: insert a row with `quantity=0` — skipped during rehydration.
    - Test `unrealized_pnl` reset: insert row with `unrealized_pnl=100.50`, verify rehydrated position has `unrealized_pnl=Decimal("0")`.
    - Test FIFO lot synthesis: rehydrate a position, verify subsequent `on_fill()` computes correct PnL against the synthetic lot's price.
    - Test `PrecisionError` skip: mock `to_execution_decimal()` to raise `PrecisionError` for one row. Verify WARNING logged, row skipped, remaining rows loaded.
    - Test `sqlite3.Error` during read: mock `cursor.execute` to raise. Verify `StateError` raised.
    - Test INFO log reports correct position count and strategy count.
    - Use `tmp_path` fixture for SQLite databases.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Tasks 9.1, 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "rehydrat"`
    - **Estimated Complexity**: Medium

  - [x]* 9.4 Write unit tests for query methods
    - Test `get_all_positions()` returns positions grouped by strategy then symbol with `Decimal` monetary fields.
    - Test `get_all_positions()` on empty table returns empty dict.
    - Test `get_positions_by_symbol()` returns all positions for a given symbol across strategies.
    - Test `get_positions_by_symbol()` returns empty list for unknown symbol.
    - Test `get_position_summary()` returns correct `position_count`, `strategy_count`, `total_notional=None`, `per_strategy_realized_pnl` dict.
    - Test `get_position_summary()` on empty table returns zeroed counts and empty dict.
    - Test `get_trades()` returns trades ordered by `trade_time DESC` with `Decimal` monetary fields.
    - Test `get_trades(strategy_name="x")` filters correctly.
    - Test `get_trades(symbol="AAPL")` filters correctly.
    - Test `get_trades(limit=5)` caps result count.
    - Test `get_risk_events()` returns events ordered by `timestamp DESC`.
    - Test `get_risk_events(strategy_name="x")` filters correctly.
    - Test `get_risk_events()` returns empty list when no events exist.
    - Use `tmp_path` fixture for SQLite databases.
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "get_all_positions or get_positions_by_symbol or get_position_summary or get_trades or get_risk_events"`
    - **Estimated Complexity**: Medium

  - [x]* 9.5 Write property test for rehydration round-trip with unrealized PnL reset (Property 5)
    - **Property 5: Rehydration Round-Trip with Unrealized PnL Reset** — for any set of persisted `VirtualPosition` rows with non-zero quantity, calling `rehydrate_positions()` into a fresh `VirtualLedger` SHALL produce positions that match the persisted data in all fields except `unrealized_pnl`, which SHALL always be `Decimal("0")` regardless of the persisted value.
    - Generate random sets of `VirtualPosition` instances via Hypothesis. Persist all. Rehydrate into a fresh ledger. Assert all fields match except `unrealized_pnl == Decimal("0")`.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 5: Rehydration Round-Trip with Unrealized PnL Reset`
    - **Validates: Requirements 4.1, 4.3, 4.4**
    - _Requirements: 4.1, 4.3, 4.4_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_5"`
    - **Estimated Complexity**: Medium

  - [x]* 9.6 Write property test for trade query filtering and ordering (Property 19)
    - **Property 19: Trade Query Filtering and Ordering** — for any set of trades belonging to multiple strategies and symbols, `get_trades(strategy_name=X)` SHALL return only trades where `strategy_name == X`, ordered by `trade_time` descending, with result count not exceeding `limit`.
    - Generate random sets of trades across multiple strategies and symbols via Hypothesis. Persist all. Query with various filter/limit combinations. Assert correct filtering, ordering, and count.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 19: Trade Query Filtering and Ordering`
    - **Validates: Requirement 10.4**
    - _Requirements: 10.4_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Tasks 7.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_19"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 11. Layer 5 — Strategy lifecycle state machine
  - [x] 11.1 Implement `register_strategy()`, `transition_state()`, `get_state()`, `get_all_states()` in `StatePersistence`
    - Define the valid transitions table as a module-level `dict[str, set[str]]`:
      - `"discovered"` to `{"validated"}`
      - `"validated"` to `{"backtested"}`
      - `"backtested"` to `{"promoted"}`
      - `"promoted"` to `{"active"}`
      - `"active"` to `{"paused", "isolated", "disabled", "flattened"}`
      - `"paused"` to `{"active", "disabled"}`
      - `"isolated"` to `{"active", "disabled"}`
      - `"flattened"` to `{"disabled"}`
      - `"disabled"` to `set()` (terminal)
    - Implement `register_strategy(self, strategy_name: str, initial_state: str = "discovered") -> None`:
      - `INSERT OR IGNORE INTO strategy_state` with `current_state=initial_state`, `last_transition_at=now_utc`, `isolation_count=0`. Idempotent on duplicate.
    - Implement `transition_state(self, strategy_name: str, to_state: str, *, reason: str = "") -> None`:
      - `SELECT current_state, isolation_count FROM strategy_state WHERE strategy_name = ?`. If missing, raise `KeyError`.
      - Validate `(current_state, to_state)` against allowed transitions table. Invalid, raise `StateTransitionError`, log ERROR with `[STRATEGY.EXEC]`.
      - If `to_state == "isolated"`: increment `isolation_count` by 1.
      - If `to_state == "active"` and `activated_at IS NULL`: set `activated_at = now_utc`. Subsequent re-activations do NOT update.
      - `UPDATE strategy_state SET current_state=?, previous_state=?, transition_reason=?, last_transition_at=?, isolation_count=?`.
      - Commit to `live_state.sqlite`.
      - Best-effort insert into `audit.sqlite` via `strategy_transitions` table (connection-per-write). Wrap audit block in bare `try/except Exception` — on failure, log WARNING, do NOT rollback `live_state.sqlite` transition.
      - If `to_state == "isolated"` and `isolation_count >= 3`: auto-transition to `disabled` with reason `"max_isolation_count_reached"`. Produce two audit records: one for the isolated transition and one for the disabled transition.
    - Implement `get_state(self, strategy_name: str) -> str`:
      - `SELECT current_state FROM strategy_state WHERE strategy_name = ?`. Missing, raise `KeyError`.
    - Implement `get_all_states(self) -> dict[str, str]`:
      - `SELECT strategy_name, current_state FROM strategy_state`. Return as dict.
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: High

  - [x] 11.2 Implement audit logging to `audit.sqlite` for lifecycle transitions
    - Within `transition_state()`, after committing to `live_state.sqlite`:
      - Open a connection to `audit.sqlite` via `sqlite3.connect(str(self._audit_db_path))`.
      - `INSERT INTO strategy_transitions (strategy_name, from_state, to_state, reason, timestamp)`.
      - Commit and close the connection (connection-per-write pattern matching `ExecutionManager._get_audit_conn()`).
      - Wrap entire audit block in bare `try/except Exception`: on failure, best-effort log WARNING with `[ORDER.MGMT]`, continue without rollback of `live_state.sqlite` transition.
    - If `self._audit_enabled is False` (audit_db_path was None), skip audit write silently.
    - The `strategy_transitions` table is append-only and never truncated.
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 12.6_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x]* 11.3 Write unit tests for lifecycle state machine
    - Test `register_strategy()` creates row with initial state `"discovered"`, `isolation_count=0`.
    - Test `register_strategy()` idempotent: second call with same name does not overwrite existing state.
    - Test ALL valid transitions from the allowed table: `discovered` to `validated`, `validated` to `backtested`, `backtested` to `promoted`, `promoted` to `active`, `active` to `paused`, `active` to `isolated`, `active` to `disabled`, `active` to `flattened`, `paused` to `active`, `paused` to `disabled`, `isolated` to `active`, `isolated` to `disabled`, `flattened` to `disabled`.
    - Test ALL invalid transitions rejected with `StateTransitionError`: e.g., `discovered` to `active`, `disabled` to `active`, `paused` to `isolated`, `flattened` to `active`.
    - Test `disabled` is terminal: no transition out of disabled for any target state.
    - Test isolation counting: transitions to `isolated` increment `isolation_count`.
    - Test auto-disable at 3 isolations: third `active` to `isolated` auto-triggers `isolated` to `disabled` with reason `"max_isolation_count_reached"`.
    - Test `activated_at` set on first `promoted` to `active` transition. Verify NOT updated on `paused` to `active`.
    - Test `get_state()` returns current state.
    - Test `get_state()` raises `KeyError` for unregistered strategy.
    - Test `get_all_states()` returns dict of all registered strategies.
    - Test audit DB receives transition records.
    - Test audit DB unavailable: transition succeeds in live_state.sqlite, WARNING logged.
    - Use `tmp_path` fixture for both databases.
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 11.1, 11.2, 11.3, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state_lifecycle.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_lifecycle.py -v`
    - **Estimated Complexity**: High

  - [x]* 11.4 Write property test for state machine transition validity (Property 7)
    - **Property 7: State Machine Transition Validity** — for any `(from_state, to_state)` pair drawn from the full set of lifecycle states, `transition_state()` SHALL succeed if and only if the pair appears in the allowed transitions table. All other pairs SHALL raise `StateTransitionError` with no database mutation.
    - Generate all possible `(from_state, to_state)` pairs from the 9 lifecycle states (81 pairs). For each pair: register a strategy in `from_state`, attempt transition. Assert success for valid pairs, `StateTransitionError` for invalid pairs, and no DB mutation on rejection.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 7: State Machine Transition Validity`
    - **Validates: Requirements 5.2, 5.3, 5.9**
    - _Requirements: 5.2, 5.3, 5.9_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_7"`
    - **Estimated Complexity**: High

  - [x]* 11.5 Write property test for dual-write on transition (Property 8)
    - **Property 8: Dual-Write on Transition** — for any valid lifecycle state transition, the `strategy_state` row in `live_state.sqlite` SHALL reflect the new `current_state` AND `strategy_transitions` in `audit.sqlite` SHALL contain a corresponding row with matching `from_state`, `to_state`, `reason`, and `timestamp`.
    - Generate random valid transition sequences via Hypothesis. Execute each. Verify `live_state.sqlite` `strategy_state.current_state` matches expected final state AND `audit.sqlite` `strategy_transitions` contains matching rows for every transition.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 8: Dual-Write on Transition`
    - **Validates: Requirements 5.4, 11.1**
    - _Requirements: 5.4, 11.1_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 11.6 Write property test for isolation counter auto-disable at three (Property 9)
    - **Property 9: Isolation Counter Auto-Disable at Three** — for any strategy, after exactly 3 transitions to `isolated` within a single process lifetime, the strategy's state SHALL be `disabled` with `transition_reason == "max_isolation_count_reached"` and `isolation_count == 3`. The audit table SHALL contain both the third `isolated` transition and the subsequent auto-`disabled` transition.
    - Generate random strategies via Hypothesis. For each: register, advance to `active`, isolate 3 times (with `isolated` to `active` recovery between each). Assert final state is `disabled`, `isolation_count == 3`, and audit has both the 3rd `isolated` and auto-`disabled` records.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 9: Isolation Counter Auto-Disable at Three`
    - **Validates: Requirement 5.5**
    - _Requirements: 5.5_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_9"`
    - **Estimated Complexity**: Medium

  - [x]* 11.7 Write property test for first activation timestamp immutability (Property 10)
    - **Property 10: First Activation Timestamp Immutability** — for any strategy that transitions to `active` N times (N >= 1), the `activated_at` column SHALL equal the UTC timestamp of the first `active` transition and SHALL NOT change on subsequent re-activations.
    - Generate random strategies via Hypothesis. Advance through the lifecycle to `active` (first activation). Record `activated_at`. Transition to `paused`, then back to `active` (re-activation). Assert `activated_at` unchanged.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 10: First Activation Timestamp Immutability`
    - **Validates: Requirement 5.6**
    - _Requirements: 5.6_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_10"`
    - **Estimated Complexity**: Medium

  - [x]* 11.8 Write property test for strategy registration idempotence (Property 11)
    - **Property 11: Strategy Registration Idempotence** — for any strategy name, calling `register_strategy()` twice with the same name SHALL leave the `strategy_state` row identical to its state after the first call. No error SHALL be raised on the duplicate.
    - Generate random strategy names via Hypothesis. Register each twice. Assert row data after second call is identical to after first call. Assert no exceptions raised.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 11: Strategy Registration Idempotence`
    - **Validates: Requirement 5.8**
    - _Requirements: 5.8_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_11"`
    - **Estimated Complexity**: Low

- [x] 12. Verify Layer 5
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 13. Layer 6 — Risk events table
  - [x] 13.1 Implement `write_risk_event()` in `StatePersistence`
    - Implement `write_risk_event(self, *, strategy_name: str, symbol: str, event_type: str, reason: str, error_code: int | None = None, gate_number: int | None = None) -> None`:
      - Validate `event_type in {"risk_gate_rejection", "ibkr_rejection"}`. If not, raise `ValueError`.
      - Derive `severity` internally: IBKR codes 201 and 203 map to `"CRITICAL"`, all other events map to `"WARNING"`.
      - Truncate `reason` to 500 characters.
      - `INSERT INTO risk_events (timestamp, strategy_name, symbol, event_type, gate_number, error_code, reason, severity)`.
      - Commit synchronously.
      - On `sqlite3.Error`: log WARNING with `[ORDER.MGMT]`, do NOT raise. Order rejection flow continues.
      - On `ValueError` (bad event_type): raise to caller.
    - The `risk_events` table is append-only. No DELETE or UPDATE methods exposed.
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x]* 13.2 Write unit tests for risk events
    - Test `write_risk_event()` with `event_type="risk_gate_rejection"`: verify row inserted with `gate_number` populated, `error_code=NULL`.
    - Test `write_risk_event()` with `event_type="ibkr_rejection"`: verify row inserted with `error_code` populated, `gate_number=NULL`.
    - Test severity derivation: error_code 201 maps to `"CRITICAL"`, error_code 203 maps to `"CRITICAL"`, error_code 110 maps to `"WARNING"`, risk_gate_rejection maps to `"WARNING"`.
    - Test invalid `event_type="invalid"` raises `ValueError`.
    - Test `reason` truncated to 500 characters.
    - Test `sqlite3.Error` during write: WARNING logged, no exception raised, order flow continues.
    - Test append-only: insert 5 events, verify 5 rows exist, verify no public method to delete/modify.
    - Use `tmp_path` fixture for SQLite databases.
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "risk_event"`
    - **Estimated Complexity**: Medium

  - [x]* 13.3 Write property test for risk event type validation (Property 12)
    - **Property 12: Risk Event Type Validation** — for any string value of `event_type`, `write_risk_event()` SHALL succeed without error if and only if `event_type` is in `{"risk_gate_rejection", "ibkr_rejection"}`. All other values SHALL raise `ValueError`.
    - Generate random strings via Hypothesis. Assert `ValueError` for all strings not in the valid set. Assert no error for valid strings.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 12: Risk Event Type Validation`
    - **Validates: Requirement 6.2**
    - _Requirements: 6.2_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_12"`
    - **Estimated Complexity**: Low

  - [x]* 13.4 Write property test for risk events append-only (Property 20)
    - **Property 20: Risk Events Append-Only** — for any sequence of N calls to `write_risk_event()`, the `risk_events` table SHALL contain exactly N rows. No public method on `StatePersistence` SHALL delete or modify existing `risk_events` rows.
    - Generate random sequences of valid risk events (1 to 20) via Hypothesis. Execute all. Assert row count equals N. Assert all ids are unique and monotonically increasing.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 20: Risk Events Append-Only`
    - **Validates: Requirement 6.4**
    - _Requirements: 6.4_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_20"`
    - **Estimated Complexity**: Low

- [x] 14. Verify Layer 6
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 15. Layer 7 — Session state tracking
  - [x] 15.1 Implement session state methods in `StatePersistence`
    - The startup upsert is already implemented in `__aenter__()` (Task 5.1). This task adds the update and shutdown methods.
    - Implement `_update_session_heartbeat(self) -> None` (private, called by heartbeat timer):
      - Count strategies currently in `active` state via `SELECT COUNT(*) FROM strategy_state WHERE current_state = 'active'`.
      - `UPDATE session_state SET last_heartbeat_time = ?, active_strategy_count = ? WHERE id = 1`.
    - Implement `mark_clean_shutdown(self) -> None`:
      - `UPDATE session_state SET session_dirty = 0, last_heartbeat_time = ? WHERE id = 1`.
      - Called by Feature 5.5 (Graceful Shutdown) as the final persistence operation.
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x]* 15.2 Write unit tests for session state tracking
    - Test startup upsert: after `__aenter__()`, verify `session_dirty=1`, `process_start_time` is recent UTC, `trading_mode` matches config.
    - Test heartbeat update: call `_update_session_heartbeat()`, verify `last_heartbeat_time` updated and `active_strategy_count` reflects current active strategies.
    - Test `mark_clean_shutdown()`: verify `session_dirty=0`, `last_heartbeat_time` updated.
    - Test singleton invariant: verify `session_state` table always contains exactly 1 row with `id=1` after any sequence of operations.
    - Test startup upsert failure: mock `sqlite3.Error` on the upsert. Verify CRITICAL logged and `sys.exit(1)` called (use `pytest.raises(SystemExit)`).
    - Use `tmp_path` fixture for SQLite databases.
    - _Requirements: 7.1, 7.2, 7.3, 7.4, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "session_state"`
    - **Estimated Complexity**: Medium

  - [x]* 15.3 Write property test for session state singleton invariant (Property 13)
    - **Property 13: Session State Singleton Invariant** — for any sequence of session state operations (startup upsert, heartbeat updates, clean shutdown), the `session_state` table SHALL contain exactly one row with `id == 1`.
    - Generate random sequences of session operations via Hypothesis (startup, N heartbeat updates, clean shutdown). After each operation, assert `SELECT COUNT(*) FROM session_state` equals 1 and `SELECT id FROM session_state` equals 1.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 13: Session State Singleton Invariant`
    - **Validates: Requirement 7.1**
    - _Requirements: 7.1_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_13"`
    - **Estimated Complexity**: Low

- [x] 16. Verify Layer 7
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 17. Layer 8 — Backup and corruption recovery
  - [x] 17.1 Implement `create_backup()` in `StatePersistence`
    - Implement `create_backup(self) -> None`:
      - Compute backup directory as `self._state_db_path.parent / "backups"`. Create via `Path.mkdir(parents=True, exist_ok=True)` on first call.
      - Compute filename: `live_state_{mode}_{YYYYMMDD_HHMMSS}.sqlite` where `{mode}` is `self._trading_mode`.
      - Same-second skip: if `YYYYMMDD_HHMMSS` matches `self._last_backup_second`, return early (skip).
      - Open destination connection via `sqlite3.connect(str(backup_path))`.
      - Call `self._conn.backup(dest_conn)`. Close dest connection.
      - Update `self._last_backup_second`.
      - Rotate: list files matching `live_state_{mode}_*.sqlite` in backup directory. If count exceeds `self._config.storage.max_backup_count`, delete oldest by filename timestamp (parse `YYYYMMDD_HHMMSS` from name, NOT filesystem mtime), one file at a time, until count equals max. Never delete the only remaining file for the current mode. On delete failure (`OSError`): log WARNING, retry next cycle.
      - Synchronous — called via `asyncio.to_thread()` by heartbeat, and directly after fill persist.
      - On any failure (`OSError`, `sqlite3.Error`): log WARNING with `[ORDER.MGMT]`, do NOT raise. Trading continues.
    - Replace the placeholder no-op in `persist_fill()` (Task 7.1) with a real `self.create_backup()` call.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x] 17.2 Implement corruption recovery in `__aenter__()`
    - Replace the placeholder `StateCorruptionError` raise in `__aenter__()` (Task 5.1) with full corruption recovery logic:
      - When `PRAGMA integrity_check` returns non-`"ok"`:
        - Log CRITICAL with `[ORDER.MGMT]` including the integrity check result and database file path.
        - Trigger CRITICAL notification via optional `notifier` dependency from `LiveContext` (if available; if None, skip without error).
        - Enumerate backup files in the backups directory matching `live_state_{mode}_*.sqlite`, sorted by filename timestamp descending (newest first).
        - Iterate newest-to-oldest: open each, run `PRAGMA integrity_check`. Stop at first `"ok"` backup.
        - If valid backup found: safe copy-then-rename sequence — copy backup to a temp file in the same directory as `live_state.sqlite`, verify the copy via `PRAGMA integrity_check`, then atomically rename temp to `live_state.sqlite`. If copy-then-rename fails, log CRITICAL and fall through to no-valid-backup behavior.
        - Log WARNING indicating which backup was restored and how many were skipped.
        - Re-open connection to the restored database and continue initialization.
      - If NO valid backup found (all backups fail, directory missing, directory empty):
        - Write incident journal entry to `logs/incidents/` per LG-08 with: timestamp, event type `"state_db_corruption"`, integrity check result, database path, backup count examined. Create the `logs/incidents/` directory via `Path.mkdir(parents=True, exist_ok=True)` if it does not exist before writing the incident file.
        - Log CRITICAL.
        - Raise `StateCorruptionError` to halt the process.
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Tasks 5.1, 17.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: High

  - [x]* 17.3 Write unit tests for backup
    - Test `create_backup()` creates a file in the backups directory with correct filename pattern.
    - Test backup file is a standalone valid SQLite: open it independently, run `PRAGMA integrity_check`, verify `"ok"`.
    - Test same-second skip: call `create_backup()` twice within the same UTC second — verify only one file created.
    - Test rotation: set `max_backup_count=3`, create 5 backups (with time.sleep or mocked timestamps). Verify only 3 files remain — the 3 newest.
    - Test rotation never deletes the only remaining file for current mode.
    - Test disk full / permission error on backup: mock `conn.backup()` to raise `OSError`. Verify WARNING logged, no exception raised, trading continues.
    - Test old file delete failure: mock `Path.unlink()` to raise `PermissionError`. Verify WARNING logged, retry on next cycle.
    - Test backup directory created if absent.
    - Use `tmp_path` fixture for all paths.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state_backup.py`
    - **Dependencies**: Task 17.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_backup.py -v -k "backup"`
    - **Estimated Complexity**: Medium

  - [x]* 17.4 Write unit tests for corruption recovery
    - Test clean database: `PRAGMA integrity_check` returns `"ok"` — proceed normally, no recovery attempted.
    - Test corrupt database with valid backup: create a database, create a backup, corrupt the primary (write garbage bytes). On `__aenter__()`, verify backup is restored, all tables present, data intact from backup.
    - Test corrupt database with all backups also corrupt: verify `StateCorruptionError` raised, incident journal written to `logs/incidents/`.
    - Test corrupt database with no backups directory: verify `StateCorruptionError` raised, incident journal written.
    - Test corrupt database with empty backups directory: verify `StateCorruptionError` raised.
    - Test multiple backups, newest corrupt, second-newest valid: verify second-newest restored, WARNING log includes skip count.
    - Test failed copy-then-rename (disk full during copy): verify falls through to `StateCorruptionError`.
    - Test optional notifier called on corruption detection. Test notifier=None does not error.
    - Use `tmp_path` fixture for all paths.
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state_backup.py`
    - **Dependencies**: Task 17.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_backup.py -v -k "corrupt"`
    - **Estimated Complexity**: High

  - [x]* 17.5 Write property test for backup produces standalone valid SQLite (Property 14)
    - **Property 14: Backup Produces Standalone Valid SQLite** — for any database state, calling `create_backup()` SHALL produce a file that is independently openable via `sqlite3.connect()` and passes `PRAGMA integrity_check` returning `"ok"`.
    - Generate random database states via Hypothesis (random positions, trades, risk events persisted). Call `create_backup()`. Open the backup file independently. Assert `PRAGMA integrity_check` returns `"ok"`. Assert all tables are queryable.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 14: Backup Produces Standalone Valid SQLite`
    - **Validates: Requirements 8.1, 8.6**
    - _Requirements: 8.1, 8.6_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 17.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_14"`
    - **Estimated Complexity**: Medium

  - [x]* 17.6 Write property test for backup rotation maintains maximum count (Property 15)
    - **Property 15: Backup Rotation Maintains Maximum Count** — for any sequence of N successful backups with `max_backup_count == M`, the number of backup files matching the current trading mode prefix SHALL never exceed M after rotation completes.
    - Generate random `max_backup_count` (1 to 10) and backup counts (1 to 30) via Hypothesis. Execute N backups (with distinct timestamps). Assert file count is at most M after each backup.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 15: Backup Rotation Maintains Maximum Count`
    - **Validates: Requirement 8.4**
    - _Requirements: 8.4_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 17.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_15"`
    - **Estimated Complexity**: Medium

- [x] 18. Verify Layer 8
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 19. Layer 9 — Heartbeat timer
  - [x] 19.1 Implement `start_heartbeat()` and `stop_heartbeat()` in `StatePersistence`
    - Implement `async def start_heartbeat(self) -> None`:
      - Create an `asyncio.Task` running a `while True` loop:
        - `await asyncio.sleep(self._config.storage.heartbeat_interval_sec)`.
        - Call `_heartbeat_batch_persist()` via `await asyncio.to_thread(self._heartbeat_batch_persist)`.
        - On success: reset `self._consecutive_heartbeat_failures = 0`.
        - On `sqlite3.Error`: increment `self._consecutive_heartbeat_failures`. Log WARNING. If `>= 3`: log CRITICAL with `[ORDER.MGMT]` indicating crash recovery data may be stale. Timer continues regardless.
      - Store task reference in `self._heartbeat_task`.
    - Implement private `_heartbeat_batch_persist(self) -> None` (synchronous, runs in thread):
      - Read all positions from `self._ledger.get_all_positions()`.
      - Write all positions via `INSERT OR REPLACE` in a single SQLite transaction (BEGIN, N writes, COMMIT — all-or-nothing).
      - Call `self._update_session_heartbeat()`.
      - Call `self.create_backup()`.
    - Implement `async def stop_heartbeat(self) -> None`:
      - If `self._heartbeat_task` is not None: cancel it. `await` the cancellation with `try/except asyncio.CancelledError`.
      - Execute one final flush via `await asyncio.to_thread(self._heartbeat_batch_persist)`.
      - Safe to call even if timer was never started (no-op if `_heartbeat_task is None`).
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Tasks 7.1, 15.1, 17.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x]* 19.2 Write unit tests for heartbeat timer
    - Test `start_heartbeat()` starts an asyncio task that is running.
    - Test heartbeat fires and persists all in-memory positions to SQLite.
    - Test heartbeat updates `session_state.last_heartbeat_time` and `active_strategy_count`.
    - Test heartbeat triggers a backup after persist.
    - Test single heartbeat failure: WARNING logged, timer continues, counter incremented.
    - Test 3 consecutive failures: CRITICAL log emitted, timer still continues.
    - Test successful heartbeat resets failure counter to 0.
    - Test `stop_heartbeat()` cancels the timer task.
    - Test `stop_heartbeat()` executes a final flush of all positions.
    - Test `stop_heartbeat()` is safe to call when timer was never started (no error).
    - Test `stop_heartbeat()` is safe to call when timer was already stopped (no error).
    - Test batch persist atomicity: all positions committed in a single transaction.
    - Use `tmp_path` fixture and `asyncio` test fixtures.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Task 19.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "heartbeat"`
    - **Estimated Complexity**: Medium

  - [x]* 19.3 Write property test for heartbeat batch persist atomicity (Property 18)
    - **Property 18: Heartbeat Batch Persist Atomicity** — for any set of N in-memory positions (1 <= N <= 100), a heartbeat persist SHALL write exactly N rows to `strategy_positions` within a single SQLite transaction — all committed atomically.
    - Generate random sets of positions (1 to 50) via Hypothesis. Populate ledger. Execute `_heartbeat_batch_persist()`. Assert `strategy_positions` row count equals N. Inject `sqlite3.Error` mid-transaction and verify zero rows committed (full rollback).
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 18: Heartbeat Batch Persist Atomicity`
    - **Validates: Requirement 3.2**
    - _Requirements: 3.2_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 19.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_18"`
    - **Estimated Complexity**: Medium

  - [x]* 19.4 Write property test for heartbeat interval config validation (Property 17)
    - **Property 17: Heartbeat Interval Config Validation** — for any integer value of `heartbeat_interval_sec`, the `StorageConfig` model SHALL accept the value if and only if it is in the range [5, 300]. Values outside this range SHALL raise a Pydantic validation error at startup.
    - Generate random integers via Hypothesis (range [-100, 1000]). Construct `StorageConfig` with each value. Assert `ValidationError` for values outside [5, 300], success for values inside.
    - Tag test exactly: `# Feature: virtual-ledger-state-persistence, Property 17: Heartbeat Interval Config Validation`
    - **Validates: Requirement 3.1**
    - _Requirements: 3.1_
    - **Files Modified**: `tests/unit/execution/test_state_properties.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_properties.py -v -k "property_17"`
    - **Estimated Complexity**: Low

- [x] 20. Verify Layer 9
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 21. Layer 10 — Integration: wire into ExecutionManager and live.py
  - [x] 21.1 Wire `StatePersistence` into `ExecutionManager` in `src/execution/execution.py`
    - Add `state_persistence: StatePersistence | None = None` parameter to `ExecutionManager.__init__()`. Store as `self._state_persistence`.
    - In `on_order_status()`, around the `self._ledger.on_fill()` call (around line 1298), add:
      - If `self._state_persistence is not None`: BEFORE calling `self._ledger.on_fill()`, capture the previous realized PnL via `previous_realized = self._ledger.get_position(strategy_name, symbol).realized_pnl`. AFTER `on_fill()` returns the updated `VirtualPosition`, compute `realized_pnl_delta = updated.realized_pnl - previous_realized`. Then call `self._state_persistence.persist_fill(position, trade_time=datetime.now(UTC), side=action, fill_qty=abs(fill_qty_decimal), fill_price=fill_price_decimal, perm_id=perm_id, realized_pnl_delta=realized_pnl_delta)` wrapped in `try/except sqlite3.Error` to log CRITICAL and continue.
    - Replace the `_write_risk_event()` stub body (lines 512-558) with delegation: if `self._state_persistence is not None`, call `self._state_persistence.write_risk_event(strategy_name=strategy_name, symbol=symbol, event_type=event_type, reason=reason, error_code=error_code, gate_number=gate_number)`. If `state_persistence is None`, fall back to the existing DEBUG log.
    - _Requirements: 2.1, 2.3, 6.1, 6.2_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Tasks 7.1, 13.1, 19.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x] 21.2 Wire `StatePersistence` into `live.py` `_run_gateway()`
    - In `_run_gateway()`, after `LiveContext` construction:
      - Add imports: `from src.execution.state import StatePersistence` and `from src.execution.execution import ExecutionManager, VirtualLedger`.
      - Set `state_db_path = Path(config.storage.live_state_db).resolve()` on `LiveContext` (currently `None`).
      - Set `audit_db_path = Path(config.storage.audit_db).resolve()` on `LiveContext` (currently `None`).
      - After the `async with gateway:` block starts, create a `VirtualLedger` and add `async with StatePersistence(context, ledger) as state_persistence:` — nested context manager.
      - Call `state_persistence.rehydrate_positions(ledger)` before strategy activation.
      - Call `await state_persistence.start_heartbeat()` after rehydration.
      - On shutdown path: call `await state_persistence.stop_heartbeat()` and `state_persistence.mark_clean_shutdown()` before `__aexit__`.
    - Update the `LiveContext` construction to pass `state_db_path` and `audit_db_path`.
    - _Requirements: 1.1, 4.10, 7.2, 12.1, 12.2, 12.3, 12.4, 12.5_
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 21.1 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Medium

  - [x] 21.3 Update `src/execution/__init__.py` to export `StatePersistence`
    - Add `from src.execution.state import StatePersistence` to the import block.
    - Add `"StatePersistence"` to the `__all__` list in alphabetical order.
    - _Requirements: NFR-4_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/__init__.py && lint-imports`
    - **Estimated Complexity**: Low

  - [x]* 21.4 Write integration tests for ExecutionManager + StatePersistence fill flow
    - Test full fill flow: create `ExecutionManager` with `StatePersistence`, inject a fill event via `on_order_status()`. Verify:
      - `VirtualLedger` updated with correct position.
      - `strategy_positions` row exists in `live_state.sqlite` with matching values.
      - `strategy_trades` row exists with correct fill details.
      - Backup file created in backups directory.
      - `strategy_trades.realized_pnl_delta` equals `updated_position.realized_pnl - previous_position.realized_pnl` (verifies the before/after delta extraction is wired correctly).
    - Test risk event delegation: trigger a risk gate rejection in `ExecutionManager`. Verify `risk_events` row inserted in `live_state.sqlite` with correct `event_type`, `gate_number`, `severity`.
    - Test `state_persistence=None` fallback: create `ExecutionManager` without persistence. Verify fill processing still works (in-memory only), risk events logged at DEBUG (stub behavior).
    - Use mock gateway, inject fill events directly.
    - Use `tmp_path` fixture for all databases.
    - _Requirements: 2.1, 2.3, 6.1, 6.2, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state_integration.py`
    - **Dependencies**: Tasks 21.1, 21.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_integration.py -v`
    - **Estimated Complexity**: High

  - [x]* 21.5 Write integration test for heartbeat lifecycle
    - Test full heartbeat lifecycle: start heartbeat, populate ledger with positions, wait for one heartbeat interval, verify positions flushed to SQLite and backup created.
    - Test stop heartbeat: call `stop_heartbeat()`, verify final flush executes and timer task is cancelled.
    - Test session state updates during heartbeat: verify `last_heartbeat_time` and `active_strategy_count` updated on each cycle.
    - Use `tmp_path` fixture and `asyncio` test fixtures.
    - _Requirements: 3.1, 3.2, 3.5, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_state_integration.py`
    - **Dependencies**: Tasks 19.1, 21.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_integration.py -v -k "heartbeat_lifecycle"`
    - **Estimated Complexity**: Medium

- [x] 22. Verify Layer 10
  - Ensure all checks pass: `ruff check src/execution/ src/core/errors.py src/core/config.py live.py` (zero violations), `ruff format --check src/execution/ src/core/errors.py src/core/config.py live.py` (zero violations), `lint-imports` (all contracts pass), `pytest tests/unit/execution/ -x --tb=short` (zero failures).

- [x] 23. Layer 11 — Final verification
  - Run full test suite and coverage check:
    - `pytest tests/unit/execution/ tests/unit/core/test_errors.py tests/unit/core/test_config.py -x --tb=short --cov=src/execution/state --cov-fail-under=100` — 100% line coverage on `src/execution/state.py`.
    - `ruff check src/execution/ src/core/errors.py src/core/config.py live.py` — zero violations.
    - `ruff format --check src/execution/ src/core/errors.py src/core/config.py live.py` — zero violations.
    - `lint-imports` — all import-linter contracts pass.
    - `pytest tests/ -x --tb=short` — zero regressions in entire test suite.
  - _Requirements: NFR-1, NFR-2, NFR-3, NFR-4_
  - **Files Modified**: None (verification only)
  - **Dependencies**: All previous tasks must be complete
  - **Testing Criteria**: All commands above pass with zero violations/failures
  - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints (tasks 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22) ensure incremental validation between layers
- Property tests validate universal correctness properties from the design document — all 20 properties are covered
- Unit tests validate specific examples and edge cases
- All tests use `tmp_path` fixtures for SQLite databases — no test writes to the project's `data/` directory
- `VirtualLedger.restore_position()` (Layer 1) must be built before `StatePersistence` can test rehydration
- The corruption recovery placeholder in `__aenter__()` (Layer 2) is replaced with full logic in Layer 8
- The `create_backup()` placeholder in `persist_fill()` (Layer 3) is replaced with real logic in Layer 8
- The `_write_risk_event()` stub in `ExecutionManager` is replaced by delegation to `StatePersistence` in Layer 10
- `live.py` wiring in Task 21.2 populates the currently-None `state_db_path` and `audit_db_path` on `LiveContext`

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["1.3", "3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3", "5.1"] },
    { "id": 3, "tasks": ["5.2", "5.3", "7.1"] },
    { "id": 4, "tasks": ["7.2", "7.3", "7.5", "7.6", "9.1", "9.2", "11.1", "13.1", "15.1"] },
    { "id": 5, "tasks": ["7.4", "9.3", "9.4", "9.5", "9.6", "11.2", "13.2", "13.3", "13.4", "15.2", "15.3"] },
    { "id": 6, "tasks": ["11.3", "11.4", "11.5", "11.6", "11.7", "11.8", "17.1"] },
    { "id": 7, "tasks": ["17.2", "17.3", "17.5", "17.6", "19.4"] },
    { "id": 8, "tasks": ["17.4", "19.1"] },
    { "id": 9, "tasks": ["19.2", "19.3", "21.1", "21.3"] },
    { "id": 10, "tasks": ["21.2", "21.4", "21.5"] }
  ]
}
```
