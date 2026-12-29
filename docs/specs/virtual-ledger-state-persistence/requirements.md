# Requirements Document

## Feature 4.5: Virtual Ledger & State Persistence

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (hybrid split — Decimal for all PnL, capital, fee computation), §2 asyncio single event loop + `asyncio.to_thread()` for blocking I/O, §5 100% coverage on live order path, §7 SQLite WAL + synchronous=NORMAL + `pathlib.Path`, §9 prohibition table (no bare `except Exception`, no mutable global state, no config mutation after boot) |
| `execution_live.md` | PRIMARY | §2 strategy isolation & recovery protocol, §3 kill switch interaction (drawdown monitoring reads aggregate PnL), §6 write-ahead order audit (already in `execution.py`), §10 order state sync (broker truth, PermId tracking, virtual ledger update on fill ONLY), §11 order audit schema (already in `execution.py`), §14 alerting severity routing |
| `contracts.md` | PRIMARY | §1 OOP (composition, DI, context managers for SQLite, max 2-level inheritance), §10 virtual ledger schema (`strategy_positions`, `strategy_trades`), §11 computation budget (not directly modified — query interface must not block hot path), §12 boot reconciliation (position verification formula), §13 strategy lifecycle states and transition rules |
| `architecture.md` | PRIMARY | §1 dual-process live/paper isolation (parameterized DB paths), §3 `src/execution/state.py` responsibility (SR-01–SR-08), §4 cross-contamination (execution↛backtest), §6 DB file isolation (`live_state.sqlite` accessed only by `live.py`/`src/execution/`), §9 `__all__` export rules |
| `data_pipeline.md` | SECONDARY | §5 UTC normalization (all timestamps stored as ISO 8601 UTC), §15 daily strategy scheduling (risk monitoring continues while signal path sleeps) |
| `product_requirements.md` | PRIMARY | §4 SR-01–SR-08 (reconciliation, dedup, PermId, WAL, backup, corruption), EM-04 (independent strategy accounting), SL-01–SL-04 (lifecycle state persistence, transition logging, dashboard exposure, invalid transition rejection), CA-03 (hard reservation — no cross-strategy borrowing) |

---

## Spec Phase Issues Cross-Reference

| Issue | Status | Resolution in This Feature |
|---|---|---|
| #4 (Strategy state table schema) | **RESOLVED** | This spec defines the `strategy_state` table with `current_state`, `previous_state`, `transition_reason`, `last_transition_at`, `isolation_count`, and `activated_at` columns. Separate table from `strategy_positions` — lifecycle is per-strategy, positions are per-strategy-per-symbol. |
| #7 (on_fill() boundary) | **CONSUMED** | Pre-decided in Feature 4.4: virtual ledger is updated by the execution engine on confirmed fill callbacks. Strategy `on_fill()` is informational only. Feature 4.5 persists the ledger state that Feature 4.4's in-memory `VirtualLedger.on_fill()` already computes. |
| #9 (Multi-strategy netting) | **ADDRESSED** | Virtual ledger supports opposing positions across strategies. `get_positions_by_symbol()` returns all positions for a symbol regardless of strategy, enabling the reconciliation formula `sum(virtual_qty per strategy) == physical_qty`. |
| #13 (Lock in dispensers threading) | **NOTED** | `StatePersistence` uses a persistent `sqlite3.Connection` accessed only from the asyncio thread. No cross-thread connection sharing. No `threading.Lock` needed — all access is single-threaded. |
| #15 (LiveContext pattern) | **ADOPTED** | `StatePersistence` receives `LiveContext` via constructor injection. Extracts `config` and `state_db_path` from it. |
| #20 (Universe strategy support) | **GUARD RAIL** | `strategy_positions` uses `UNIQUE(strategy_name, symbol)` — supports multiple symbols per strategy. No single-symbol assumptions. Universe strategies (Phase 8) can store portfolio positions without schema change. |
| #29 (Dual dispatch mode) | **GUARD RAIL** | Virtual ledger and state persistence are dispatch-mode-agnostic. Fill events arrive from `ExecutionManager.on_order_status()` regardless of whether signals came from tick-based or historical-wake dispatch. |

---

## Audit & Backlog Cross-Reference

| Source | Item | Relevance |
|---|---|---|
| Track C audit (C-01) | `src/live/` → `src/gateway/` + `src/execution/` split | Feature 4.5 creates `src/execution/state.py`. |
| Track C audit (C-08) | LiveContext adopted for Phase 4 | Constructor receives `LiveContext`. `state_db_path` field exists on `LiveContext` (currently `None`). |
| Track C audit (C-12) | `ErrorPolicy` + `IBKR_ERROR_POLICIES` in `src/core/errors.py` | Risk events table stores `error_code` referencing these policies. |
| Feature 4.4 review (T2) | `_write_risk_event()` stub in `execution.py` | **DIRECTLY RESOLVED** — Feature 4.5 creates the `risk_events` table and replaces the stub with real SQLite writes. |
| Feature 4.4 review (T3) | Connection-per-write pattern in `_get_audit_conn()` | Feature 4.5 uses a persistent connection for `live_state.sqlite` (asyncio-thread-only, no cross-thread concern). The audit DB connection pattern in `execution.py` remains separate — `_get_audit_conn()` targets `audit.sqlite`, not `live_state.sqlite`. |
| Feature 4.4 review (T3) | Gate 6 concentration per-symbol pricing | Virtual ledger's `get_positions_by_symbol()` and `get_all_positions()` provide the data foundation for accurate per-symbol concentration calculation. |
| Review backlog — Track A/B | T2: mypy strict mode (371 errors) | Feature 4.5 will include type annotations on all public APIs. Does not take on the project-wide mypy remediation. |

---

## Introduction

Feature 4.5 adds SQLite persistence beneath the in-memory `VirtualLedger` (built in Feature 4.4) and introduces the strategy lifecycle state machine. The feature creates `src/execution/state.py` containing `StatePersistence` — the persistence layer for `live_state.sqlite` — which handles:

1. **Position persistence**: Writing `VirtualPosition` snapshots to `strategy_positions` on every fill and on a periodic heartbeat timer.
2. **Trade history**: Recording every fill as a row in `strategy_trades` for audit trail and drift analysis.
3. **Strategy lifecycle state machine**: Managing the `strategy_state` table with valid transitions, isolation counting, and audit DB logging.
4. **Risk events table**: Replacing the `_write_risk_event()` stub in `execution.py` with real dual-channel persistence (SQLite + JSON log).
5. **Session state**: Tracking process liveness for Feature 4.6 boot reconciliation and Feature 2.3 download safety gate.
6. **Rehydration**: Loading persisted positions back into the in-memory `VirtualLedger` on process restart.
7. **Backup**: Periodic SQLite `.backup()` with configurable rotation for crash recovery.
8. **Corruption recovery**: `PRAGMA integrity_check` at startup with backup fallback and incident journal on failure.

The `VirtualLedger` class in `src/execution/execution.py` remains the in-memory authority for position state. `StatePersistence` is the persistence adapter that `ExecutionManager` calls after `VirtualLedger.on_fill()` returns an updated `VirtualPosition`.

---

## Glossary

- **State_Persistence**: The `StatePersistence` class in `src/execution/state.py` — manages all SQLite I/O for `live_state.sqlite`.
- **Virtual_Ledger**: The `VirtualLedger` class in `src/execution/execution.py` — in-memory per-strategy position tracker (already built in Feature 4.4).
- **Virtual_Position**: The `VirtualPosition` frozen dataclass in `src/execution/execution.py` — immutable snapshot of a per-strategy, per-symbol position.
- **Execution_Manager**: The `ExecutionManager` class in `src/execution/execution.py` — orchestrates signals through the risk gate and calls `StatePersistence` after fill processing.
- **Lifecycle_State_Machine**: The set of valid strategy states (`discovered`, `validated`, `backtested`, `promoted`, `active`, `paused`, `isolated`, `flattened`, `disabled`) and their permitted transitions, persisted in the `strategy_state` table.
- **Risk_Events_Table**: The `risk_events` table in `live_state.sqlite` — records risk gate rejections and IBKR order rejections for audit and dashboarding.
- **Session_State_Table**: The `session_state` table in `live_state.sqlite` — tracks process liveness, boot timestamps, and shutdown cleanliness for reconciliation and download safety checks.
- **LiveContext**: A frozen dataclass in `src/core/context.py` bundling shared Phase 4 infrastructure dependencies.
- **Heartbeat_Persist**: A periodic asyncio timer (configurable, default 30 seconds) that flushes all dirty in-memory positions to SQLite, ensuring crash recovery data is never more than one heartbeat interval stale.
- **Backup_Rotation**: A configurable number of `.backup()` copies (default 5) stored in `data/backups/`, rotated FIFO-style.

---

## Requirements

### Requirement 1: SQLite Database Initialization and Connection Management

**User Story:** As the live process, I want `live_state.sqlite` to be initialized with correct schemas and pragmas at startup, so that all persistence operations have a reliable foundation.

**Traceability:** SR-06, SL-01

#### Acceptance Criteria

1. WHEN State_Persistence is constructed with a `LiveContext` whose `state_db_path` is not `None`, THE State_Persistence SHALL open a persistent `sqlite3.Connection` to `live_state.sqlite` at the path specified by `LiveContext.state_db_path`, using `pathlib.Path` for all path construction. IF `state_db_path` is `None`, THEN THE State_Persistence SHALL raise a `StateError` with a message indicating the missing path.
2. WHEN the connection is opened, THE State_Persistence SHALL create the parent directory of `state_db_path` if it does not already exist (using `pathlib.Path.mkdir(parents=True, exist_ok=True)`) before calling `sqlite3.connect()`.
3. WHEN the connection is opened, THE State_Persistence SHALL set `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL` (SR-06), and SHALL verify that the journal mode is active by querying `PRAGMA journal_mode` and confirming the result equals `"wal"` (case-insensitive). IF the journal mode cannot be set to WAL, THEN THE State_Persistence SHALL log WARNING with `[ORDER.MGMT]` domain tag indicating the fallback mode.
4. THE State_Persistence SHALL create all required tables idempotently (`CREATE TABLE IF NOT EXISTS`) during initialization: `strategy_positions`, `strategy_trades`, `strategy_state`, `risk_events`, and `session_state`.
5. THE State_Persistence SHALL use a single persistent connection accessed exclusively from the asyncio thread. THE State_Persistence SHALL NOT share this connection across threads.
6. THE State_Persistence SHALL implement the context manager protocol (`__aenter__`/`__aexit__`) to guarantee connection closure on shutdown or exception, matching `contracts.md` §1 context manager rules.
7. IF the connection cannot be opened (file permission error, directory creation failure, `sqlite3.OperationalError`, or `OSError`), THEN THE State_Persistence SHALL log CRITICAL with `[ORDER.MGMT]` domain tag including the `state_db_path` and the exception message, and raise a `StateError` exception to prevent the live process from starting without persistence.

---

### Requirement 2: Position Persistence on Fill

**User Story:** As the execution engine, I want every confirmed fill to be persisted to SQLite immediately after updating the in-memory ledger, so that position state survives process crashes.

**Traceability:** SR-04, SR-07, EM-04, contracts.md §10

#### Acceptance Criteria

1. WHEN `ExecutionManager.on_order_status()` processes a fill event with `fill_delta > 0`, THE State_Persistence SHALL write the resulting `VirtualPosition` to the `strategy_positions` table using `INSERT OR REPLACE` keyed on `UNIQUE(strategy_name, symbol)`. THE written row SHALL include all `VirtualPosition` fields: `strategy_name`, `symbol`, `side`, `quantity`, `avg_entry_price`, `entry_time` (ISO 8601 UTC TEXT), `last_update_time` (ISO 8601 UTC TEXT), `perm_id`, `unrealized_pnl`, and `realized_pnl`.
2. THE State_Persistence SHALL store all monetary fields (`quantity`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl`) as `REAL` in SQLite, converting from `decimal.Decimal` at the write boundary via `float()`. THE State_Persistence SHALL convert `REAL` columns back to `decimal.Decimal` at the read boundary via `to_execution_decimal()`. THE State_Persistence SHALL store `entry_time` and `last_update_time` as TEXT in ISO 8601 UTC format, consistent with all other timestamp columns in `live_state.sqlite`.
3. WHEN a fill is persisted, THE State_Persistence SHALL also insert a row into `strategy_trades` recording the fill event: `strategy_name`, `symbol`, `trade_time` (ISO 8601 UTC), `side` (`"BUY"` or `"SELL"`), `quantity` (unsigned absolute value of the fill delta — sign is captured by the `side` column), `fill_price`, `perm_id`, `commission` (default 0.0 until Feature 5.2 wires real commissions), and `realized_pnl_delta`.
4. THE State_Persistence SHALL commit both the position update and the trade insert in a single SQLite transaction (atomic — both succeed or both roll back).
5. THE `strategy_trades` table SHALL use auto-incrementing primary keys and never delete rows. THE trade history is an append-only audit trail.
6. IF the SQLite write fails with a `sqlite3.Error` (including `sqlite3.OperationalError` for disk full or locked database, and `sqlite3.DatabaseError` for I/O errors), THEN THE State_Persistence SHALL log CRITICAL with `[ORDER.MGMT]` domain tag including `strategy_name`, `symbol`, and the exception message. THE in-memory ledger state remains authoritative for this specific failure scenario — the persistence failure does NOT roll back the in-memory update, because the in-memory `VirtualLedger` holds the correct post-fill state and the SQLite layer is the durable copy that failed to sync. Non-SQLite exceptions (e.g., programming errors, type errors) SHALL propagate normally and are NOT covered by this in-memory authority principle. THE State_Persistence SHALL NOT catch any exception broader than `sqlite3.Error` for this operation.

---

### Requirement 3: Periodic Heartbeat Persistence

**User Story:** As the system operator, I want positions to be persisted periodically even without new fills, so that crash recovery data is never more than 30 seconds stale.

**Traceability:** SR-07

#### Acceptance Criteria

1. THE State_Persistence SHALL run an `asyncio` periodic timer at a configurable interval (default 30 seconds, minimum 5 seconds, maximum 300 seconds) that flushes all in-memory positions to SQLite. IF the configured interval is outside the 5–300 second range, THEN THE State_Persistence SHALL raise a `ConfigurationError` at startup.
2. WHEN the heartbeat fires, THE State_Persistence SHALL iterate over all positions in the in-memory `VirtualLedger` via `get_all_positions()` and write each to `strategy_positions` via `INSERT OR REPLACE` within a single SQLite transaction (all positions committed atomically — either all succeed or all roll back).
3. THE heartbeat persistence SHALL execute within `asyncio.to_thread()` to avoid blocking the event loop, since a batch write of up to 100 positions must complete within the 50 millisecond NFR-1 budget.
4. IF a heartbeat persistence fails, THEN THE State_Persistence SHALL log WARNING with `[ORDER.MGMT]` domain tag including the exception type and message. THE timer SHALL continue — a single heartbeat failure does NOT disable future heartbeats. IF 3 consecutive heartbeat persists fail, THEN THE State_Persistence SHALL escalate to CRITICAL log with `[ORDER.MGMT]` domain tag indicating that crash recovery data may be stale beyond the configured interval.
5. THE heartbeat timer SHALL be cancellable during graceful shutdown (Feature 5.5). Cancellation requires both that the shutdown sequence has been initiated AND that the timer is currently active (not already stopped or never started). WHEN the timer is cancelled, THE State_Persistence SHALL execute one final flush of all positions before completing cancellation, so that the most recent state is persisted prior to process exit. IF the timer is not active at shutdown time (e.g., never started due to configuration, or already stopped), THE State_Persistence SHALL still execute the final flush without error.
6. THE State_Persistence SHALL NOT execute a heartbeat persist and a fill-triggered persist (Requirement 2) concurrently. Both operations use the same persistent `sqlite3.Connection` via `asyncio.to_thread()`, and the asyncio event loop SHALL serialize these calls so that only one `to_thread()` write operation is in flight at a time.

---

### Requirement 4: Position Rehydration on Startup

**User Story:** As the live process, I want persisted positions to be loaded back into the in-memory `VirtualLedger` at startup, so that state is restored after a restart.

**Traceability:** SR-01, contracts.md §12

#### Acceptance Criteria

1. THE State_Persistence SHALL expose a `rehydrate_positions(ledger: VirtualLedger)` method that reads all rows from `strategy_positions` where `ABS(quantity) > 0` and populates the in-memory ledger, skipping rows with zero quantity.
2. WHEN rehydrating, THE State_Persistence SHALL convert the columns `quantity`, `avg_entry_price`, `unrealized_pnl`, and `realized_pnl` from SQLite `REAL` to `decimal.Decimal` using `to_execution_decimal()` from `src/core/precision.py`. Non-monetary columns (`strategy_name`, `symbol`, `side`, `entry_time`, `last_update_time`, `perm_id`) SHALL NOT be passed through `to_execution_decimal()`.
3. THE rehydration SHALL reconstruct `VirtualPosition` instances with all persisted fields: `strategy_name`, `symbol`, `side`, `quantity`, `avg_entry_price`, `entry_time`, `last_update_time`, `perm_id`, `unrealized_pnl`, `realized_pnl`.
4. THE rehydration SHALL set `unrealized_pnl` to `Decimal("0")` regardless of the persisted value, because mark-to-market is only valid with live price data (not available at boot).
5. WHEN a position with non-zero quantity is rehydrated, THE State_Persistence SHALL initialise the corresponding FIFO lot deque with a single synthetic lot whose price equals the persisted `avg_entry_price` and whose remaining quantity equals `abs(quantity)`, so that subsequent `on_fill()` calls compute correct FIFO cost basis.
6. WHEN rehydration completes, THE State_Persistence SHALL log INFO with `[ORDER.MGMT]` domain tag reporting the count of positions loaded and the count of distinct strategies.
7. IF `strategy_positions` is empty or contains only zero-quantity rows (first launch or clean slate), THE rehydration SHALL succeed with zero positions loaded and log INFO accordingly.
8. IF `to_execution_decimal()` raises `PrecisionError` for any column value in a row, THEN THE State_Persistence SHALL log WARNING with `[ORDER.MGMT]` domain tag identifying the strategy name, symbol, and the offending column, skip that row, and continue rehydrating remaining rows.
9. IF the database read fails during rehydration (e.g., `sqlite3.Error` from a corrupt file, SQL execution error, or I/O failure), THEN THE State_Persistence SHALL raise a `StateError` that prevents process startup, because position state integrity is a prerequisite for safe operation. THE `strategy_positions` table is guaranteed to exist after initialization (Requirement 1 AC4 creates it via `CREATE TABLE IF NOT EXISTS`), so a missing table at rehydration time indicates an initialization failure and SHALL be treated as a database read error.
10. THE rehydration SHALL be called BEFORE any strategy activation and BEFORE boot reconciliation (Feature 4.6) reads positions.

---

### Requirement 5: Strategy Lifecycle State Machine

**User Story:** As the strategy dispatcher, I want a persisted state machine governing strategy lifecycle transitions, so that strategy activation, isolation, and disabling are controlled and auditable.

**Traceability:** SL-01, SL-02, SL-03, SL-04, contracts.md §13

#### Acceptance Criteria

1. THE State_Persistence SHALL manage the `strategy_state` table with columns: `strategy_name` (TEXT PRIMARY KEY), `current_state` (TEXT NOT NULL), `previous_state` (TEXT), `transition_reason` (TEXT), `last_transition_at` (TEXT NOT NULL, ISO 8601 UTC), `isolation_count` (INTEGER DEFAULT 0), and `activated_at` (TEXT, ISO 8601 UTC — records when the strategy first entered `active`, nullable).
2. THE State_Persistence SHALL enforce the following valid transitions:

   | From | Allowed To |
   |------|-----------|
   | `discovered` | `validated` |
   | `validated` | `backtested` |
   | `backtested` | `promoted` |
   | `promoted` | `active` |
   | `active` | `paused`, `isolated`, `disabled`, `flattened` |
   | `paused` | `active`, `disabled` |
   | `isolated` | `active`, `disabled` |
   | `flattened` | `disabled` |
   | `disabled` | (terminal — no outbound transitions) |

3. IF a requested transition is not in the allowed set, THEN THE State_Persistence SHALL reject the transition, log ERROR with `[STRATEGY.EXEC]` domain tag including the current state, requested state, and strategy name, and raise a `StateTransitionError`.
4. WHEN a valid transition occurs, THE State_Persistence SHALL atomically update the `strategy_state` row (setting `current_state`, `previous_state`, `transition_reason`, `last_transition_at`) and insert a transition record into the audit DB (`audit.sqlite`) containing `strategy_name`, `from_state`, `to_state`, `reason`, and `timestamp` (ISO 8601 UTC) for SL-02 compliance.
5. WHEN a strategy transitions to `isolated`, THE State_Persistence SHALL increment `isolation_count` by 1. IF `isolation_count` reaches 3 within the current process lifetime (a single `live.py` invocation, as tracked by the `session_state` table's `process_start_time`), THE State_Persistence SHALL auto-transition to `disabled` with reason `"max_isolation_count_reached"` (execution_live.md §2), producing two audit records: one for the transition to `isolated` and one for the auto-transition to `disabled`.
6. WHEN a strategy transitions to `active` for the first time, THE State_Persistence SHALL record `activated_at` with the current UTC timestamp. Subsequent re-activations (e.g., `paused` → `active`) SHALL NOT update `activated_at`.
7. THE State_Persistence SHALL expose `get_state(strategy_name) -> str` returning the current lifecycle state, and `get_all_states() -> dict[str, str]` returning `{strategy_name: current_state}` for all tracked strategies. IF `strategy_name` does not exist in the `strategy_state` table, THEN `get_state()` SHALL raise a `KeyError`.
8. THE State_Persistence SHALL expose `register_strategy(strategy_name, initial_state="discovered")` for adding new strategies to the state table. IF a row with the same `strategy_name` already exists, THEN `register_strategy()` SHALL leave the existing row unchanged and not raise an error (idempotent on duplicate).
9. `disabled` SHALL be a terminal state. THE State_Persistence SHALL NOT allow any transition out of `disabled`. Reactivation requires explicit operator intervention (delete the row and re-register, handled outside Feature 4.5's scope).

---

### Requirement 6: Risk Events Table

**User Story:** As the system operator, I want risk gate rejections and IBKR order rejections to be persisted to a queryable table, so that I can audit rejection patterns and diagnose risk gate behavior.

**Traceability:** execution_live.md §11, Feature 4.4 T2 `_write_risk_event()` stub

#### Acceptance Criteria

1. THE State_Persistence SHALL create and manage a `risk_events` table in `live_state.sqlite` with columns: `id` (INTEGER PRIMARY KEY AUTOINCREMENT), `timestamp` (TEXT NOT NULL, ISO 8601 UTC), `strategy_name` (TEXT NOT NULL), `symbol` (TEXT NOT NULL), `event_type` (TEXT NOT NULL — `"risk_gate_rejection"` or `"ibkr_rejection"`), `gate_number` (INTEGER, nullable — populated for risk gate rejections, NULL for IBKR rejections), `error_code` (INTEGER, nullable — populated for IBKR rejections, NULL for risk gate rejections), `reason` (TEXT NOT NULL, maximum 500 characters), `severity` (TEXT NOT NULL — `"WARNING"` or `"CRITICAL"`, derived internally by the persistence layer from `event_type` and `error_code`: IBKR codes 201 and 203 map to `"CRITICAL"`, all other events map to `"WARNING"`).
2. THE State_Persistence SHALL expose a `write_risk_event(...)` method accepting keyword arguments `strategy_name: str`, `symbol: str`, `event_type: str`, `reason: str`, `error_code: int | None`, and `gate_number: int | None` — matching the existing `_write_risk_event()` stub signature in `ExecutionManager`. THE method SHALL validate that `event_type` is one of `{"risk_gate_rejection", "ibkr_rejection"}` and raise `ValueError` if an unrecognized value is passed. THE method SHALL derive the `severity` value internally and SHALL NOT require the caller to pass it. THE method SHALL insert a row and commit synchronously.
3. WHEN `live.py` starts and State_Persistence is initialized, THE State_Persistence SHALL create the `risk_events` table using `CREATE TABLE IF NOT EXISTS` before any strategy activation or order submission begins.
4. THE `risk_events` table SHALL be append-only. Rows SHALL NOT be deleted or updated after insertion. THE State_Persistence SHALL NOT expose any method that deletes or modifies existing `risk_events` rows.
5. IF the risk event write fails due to a `sqlite3.Error`, THEN THE State_Persistence SHALL log WARNING with `[ORDER.MGMT]` domain tag including the failed `strategy_name`, `symbol`, and `event_type`. THE failure SHALL NOT raise an exception to the caller and SHALL NOT block or delay the order rejection flow. Non-SQLite exceptions (e.g., `TypeError`, `ValueError` from malformed arguments) SHALL propagate normally to the caller.

---

### Requirement 7: Session State Tracking

**User Story:** As the boot reconciliation process, I want to know whether the previous session shut down cleanly and when it last persisted state, so that I can determine whether reconciliation is needed.

**Traceability:** SR-01, Feature 4.6 dependency, Feature 2.3 download safety gate

#### Acceptance Criteria

1. THE State_Persistence SHALL create and manage a `session_state` table in `live_state.sqlite` with columns: `id` (INTEGER PRIMARY KEY — always 1, single-row singleton), `session_dirty` (INTEGER NOT NULL — 1 while session is in progress, 0 after clean shutdown), `process_start_time` (TEXT NOT NULL, ISO 8601 UTC), `last_heartbeat_time` (TEXT NOT NULL, ISO 8601 UTC), `trading_mode` (TEXT NOT NULL — `"live"` or `"paper"`), `active_strategy_count` (INTEGER NOT NULL DEFAULT 0).
2. WHEN the live process starts, THE State_Persistence SHALL create the `session_state` table if it does not exist, then upsert the singleton row with `session_dirty` = 1, `process_start_time` = current UTC, `last_heartbeat_time` = current UTC, `active_strategy_count` = 0, and `trading_mode` from `config.ibkr.trading_mode`. IF the upsert write to SQLite fails, THEN THE State_Persistence SHALL log `[ORDER.MGMT] CRITICAL`, write an incident record to `logs/incidents/`, and terminate the process via `sys.exit(1)`.
3. WHEN each heartbeat persist completes, THE State_Persistence SHALL update `last_heartbeat_time` to current UTC and `active_strategy_count` to the count of strategies currently in `active` lifecycle state.
4. WHEN the process shuts down gracefully (Feature 5.5) and ALL shutdown steps complete successfully, THE State_Persistence SHALL set `session_dirty` = 0 and update `last_heartbeat_time` to current UTC as the final state snapshot. IF any shutdown step fails before the `session_dirty` update executes, THE State_Persistence SHALL leave `session_dirty` = 1 so that the next boot treats the prior session as a crash requiring full reconciliation.
5. WHEN Feature 4.6 (Boot Reconciliation) starts, it SHALL read the `session_state` singleton row. IF `session_dirty` = 1, THEN THE reconciliation process SHALL treat the previous session as a crash and perform full position reconciliation. IF `session_dirty` = 0, THEN THE reconciliation process SHALL still verify positions via `reqPositions()` but MAY skip order-state recovery for previously-acknowledged orders.
6. IF the `session_state` table does not exist or the singleton row is absent when Feature 4.6 reads it, THEN THE reconciliation process SHALL treat this as an unknown prior state and perform full position reconciliation.
7. WHEN Feature 2.3 (Data Download Standalone) checks for live positions, it SHALL query `session_state.session_dirty` and `strategy_positions` to determine whether downloads are safe during market hours.

---

### Requirement 8: SQLite Backup and Rotation

**User Story:** As the system operator, I want periodic SQLite backups with rotation, so that I can recover from database corruption without losing more than one backup interval of state.

**Traceability:** SR-07, SR-08

#### Acceptance Criteria

1. THE State_Persistence SHALL perform a full SQLite backup using `conn.backup(dest_conn)` at two trigger points: (a) on every fill event (after the position persist completes), and (b) on the periodic heartbeat timer (after the heartbeat persist completes).
2. THE backup SHALL execute within `asyncio.to_thread()` to avoid blocking the event loop.
3. THE backup destination directory SHALL be a sibling `backups/` directory relative to the `live_state.sqlite` path resolved from `LiveContext.state_db_path` using `pathlib.Path`. WHEN the `backups/` directory does not exist, THE State_Persistence SHALL create it via `Path.mkdir(parents=True, exist_ok=True)` before the first backup attempt. THE backup filename SHALL follow the pattern `live_state_{mode}_{timestamp}.sqlite` where `{mode}` is the `config.ibkr.trading_mode` value (`live` or `paper`) and `{timestamp}` is UTC formatted as `YYYYMMDD_HHMMSS`. IF two backup triggers occur within the same UTC second, THE State_Persistence SHALL skip the second backup.
4. THE State_Persistence SHALL maintain a configurable maximum backup count with default 5 and minimum 1 (enforced at config validation). WHEN the count of backup files matching the current trading mode prefix exceeds the configured maximum after a successful backup write, THE State_Persistence SHALL delete the oldest file as determined by the timestamp parsed from the filename (not filesystem modification time), one file at a time, until the count equals the maximum. THE rotation SHALL never delete the only remaining backup file for the current trading mode. IF an old backup file cannot be deleted (permission error, file locked), THE State_Persistence SHALL log WARNING with `[ORDER.MGMT]` domain tag and retry the cleanup on the next successful backup cycle, continuing to attempt deletion of overdue files until the count is brought within the configured maximum.
5. IF the backup fails (disk full, permission error, or any `OSError`), THEN THE State_Persistence SHALL log WARNING with `[ORDER.MGMT]` domain tag including the exception type and message. THE backup failure SHALL NOT raise an exception to the caller and SHALL NOT block trading operations.
6. THE backup files SHALL be full, standalone SQLite databases that can be opened independently via `sqlite3.connect()` without the main `live_state.sqlite`.
7. THE State_Persistence SHALL treat backup operations as lower priority than fill-triggered persists (Requirement 2) and heartbeat persists (Requirement 3). IF a fill persist or heartbeat persist is pending when a backup would be triggered, THE backup SHALL be deferred until the persist completes. THE backup SHALL NOT delay or block any position persistence operation. This is naturally enforced by the asyncio event loop's `to_thread()` serialization — backup tasks queued behind persist tasks wait their turn.

---

### Requirement 9: Corruption Recovery at Startup

**User Story:** As the live process, I want database integrity to be verified at startup and automatically recover from corruption using the latest backup, so that a corrupted database does not prevent the system from starting.

**Traceability:** SR-08

#### Acceptance Criteria

1. WHEN `StatePersistence` initializes, THE State_Persistence SHALL run `PRAGMA integrity_check` on `live_state.sqlite` before creating tables or reading any data.
2. IF `integrity_check` returns `"ok"`, THEN THE State_Persistence SHALL proceed with normal initialization.
3. IF `integrity_check` returns any result other than `"ok"`, THEN THE State_Persistence SHALL:
   - Log CRITICAL with `[ORDER.MGMT]` domain tag including the integrity check result and the full database file path.
   - Enumerate all backup files in the backups directory, sorted by filename timestamp descending (newest first).
   - Iterate through backup files in newest-to-oldest order, running `PRAGMA integrity_check` on each candidate. THE iteration SHALL stop at the first backup that returns `"ok"`.
4. IF a valid backup is found, THEN THE State_Persistence SHALL replace `live_state.sqlite` with the backup using a safe copy-then-rename sequence: copy the backup to a temporary file in the same directory as `live_state.sqlite`, verify the copy via `PRAGMA integrity_check`, then atomically rename the temporary file to `live_state.sqlite`. IF the copy-then-rename sequence itself fails (e.g., disk full during copy, permission error on rename), THEN THE State_Persistence SHALL log CRITICAL with `[ORDER.MGMT]` domain tag including the backup file path and the exception, leave the original corrupted `live_state.sqlite` in place, and fall through to AC5 behavior (incident journal + halt). THE State_Persistence SHALL log WARNING with `[ORDER.MGMT]` domain tag indicating which backup file was restored and how many backups were skipped as corrupt. THE State_Persistence SHALL continue initialization with the restored database.
5. IF no valid backup exists (all backups fail integrity check, backups directory does not exist, or backups directory is empty), THEN THE State_Persistence SHALL:
   - Write an incident journal entry to `logs/incidents/` (per LG-08) with: timestamp (ISO 8601 UTC), event type `"state_db_corruption"`, the integrity check result from the primary database, the database file path, the number of backup files examined, and a note that no valid backup was available.
   - Log CRITICAL with `[ORDER.MGMT]` domain tag.
   - Raise a `StateCorruptionError` to halt the process.
6. WHEN corruption is detected (immediately upon `integrity_check` returning a non-`"ok"` result, BEFORE attempting backup restoration), THE State_Persistence SHALL trigger a CRITICAL-severity notification via the alerting integration so the operator is informed at the earliest possible moment. IF the notification subsystem is not yet wired (pre-Feature 6.1), THE State_Persistence SHALL accept an optional notifier dependency that defaults to `None` and skip the notification without error.
7. THE corruption check and recovery sequence SHALL complete BEFORE any other StatePersistence method is called.

---

### Requirement 10: Query Interface for Downstream Consumers

**User Story:** As downstream features (dashboard, drift monitor, kill switch, capital allocator), I want to query the virtual ledger's persisted state without direct SQLite access, so that all state reads go through a single controlled interface.

**Traceability:** SL-03, EM-04, CA-03

#### Acceptance Criteria

1. THE State_Persistence SHALL expose `get_all_positions() -> dict[str, dict[str, VirtualPosition]]` returning all persisted positions grouped by strategy name then symbol, with the monetary REAL columns (`quantity`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl`) converted to `decimal.Decimal` via `to_execution_decimal()`.
2. THE State_Persistence SHALL expose `get_positions_by_symbol(symbol: str) -> list[VirtualPosition]` returning all positions across all strategies for a given symbol. IF no positions exist for the given symbol, THE method SHALL return an empty list.
3. THE State_Persistence SHALL expose `get_position_summary() -> dict[str, object]` returning aggregate statistics: `position_count` (int — total non-FLAT positions), `strategy_count` (int — distinct strategy names with at least one non-FLAT position), `total_notional` (always `None` until Feature 5.4 wires last-price data), and `per_strategy_realized_pnl` (dict[str, Decimal] — mapping each strategy name to its cumulative realized PnL across all symbols). IF no positions exist, THE method SHALL return zeroed counts, `None` for `total_notional`, and an empty dict for `per_strategy_realized_pnl`.
4. THE State_Persistence SHALL expose `get_trades(strategy_name: str | None = None, symbol: str | None = None, limit: int = 100) -> list[dict]` returning recent trades filtered by optional strategy and symbol, ordered by `trade_time DESC`, capped at `limit` rows (1 ≤ limit ≤ 10000). THE monetary REAL columns in each returned dict (`quantity`, `fill_price`, `commission`, `realized_pnl_delta`) SHALL be converted to `decimal.Decimal` via `to_execution_decimal()`.
5. THE State_Persistence SHALL expose `get_risk_events(strategy_name: str | None = None, limit: int = 100) -> list[dict]` returning recent risk events filtered by optional strategy, ordered by `timestamp DESC`, capped at `limit` rows (1 ≤ limit ≤ 10000). IF no matching events exist, THE method SHALL return an empty list.
6. THE position query methods (`get_all_positions`, `get_positions_by_symbol`, `get_position_summary`) SHALL convert the monetary REAL columns to `decimal.Decimal` at the read boundary using `to_execution_decimal()`. THE trade query method (`get_trades`) SHALL convert its monetary REAL columns to `decimal.Decimal` via `to_execution_decimal()`.
7. ALL query methods SHALL be synchronous methods called from the asyncio thread. IF a query scans more than 1000 rows, THE caller SHALL wrap the call in `asyncio.to_thread()` to avoid blocking the event loop.

---

### Requirement 11: Transition Audit Logging to audit.sqlite

**User Story:** As the system operator, I want every strategy state transition to be logged to the audit database, so that I have a permanent record of when and why strategies changed state.

**Traceability:** SL-02

#### Acceptance Criteria

1. WHEN a strategy lifecycle transition occurs, THE State_Persistence SHALL insert a row into a `strategy_transitions` table in `audit.sqlite` with columns: `id` (INTEGER PRIMARY KEY AUTOINCREMENT), `strategy_name` (TEXT NOT NULL), `from_state` (TEXT), `to_state` (TEXT NOT NULL), `reason` (TEXT), `timestamp` (TEXT NOT NULL, ISO 8601 UTC). THE `strategy_transitions` table SHALL be created (via CREATE TABLE IF NOT EXISTS) during `StatePersistence` initialization.
2. THE audit DB connection SHALL be opened, used for the single INSERT, committed, and closed per write — the same connection-per-write pattern used by `ExecutionManager._get_audit_conn()` for `audit.sqlite`.
3. THE audit DB write SHALL NOT block or fail the state transition. THE State_Persistence SHALL wrap the entire audit write block (connection open, INSERT, commit, close, and any associated logging) in a bare `try/except Exception` to guarantee the `live_state.sqlite` transition proceeds even if unexpected errors occur in the audit or logging code itself. Within the except handler, THE State_Persistence SHALL make a best-effort attempt to log WARNING with `[ORDER.MGMT]` domain tag including the strategy name, the attempted from_state and to_state, and the exception message, and allow the `live_state.sqlite` transition to proceed without rollback. This bare `except Exception` is scoped exclusively to the audit write block and does not violate the "no bare except in live path" rule, because the audit write is a non-critical secondary operation — the primary `live_state.sqlite` transition has already committed at this point.
4. THE `strategy_transitions` table SHALL be append-only and never truncated or deleted.

---

### Requirement 12: Dual-Process Isolation

**User Story:** As the system architecture, I want live and paper trading processes to use completely independent state databases, so that kill switch activation on one process does not affect the other.

**Traceability:** architecture.md §1

#### Acceptance Criteria

1. THE State_Persistence SHALL resolve the `live_state.sqlite` path from `LiveContext.state_db_path`, which is parameterized per trading mode in the config (`data/live_state.sqlite` for live, `data/paper_state.sqlite` for paper).
2. THE State_Persistence SHALL resolve the `audit.sqlite` path from `LiveContext.audit_db_path`, parameterized per trading mode in the config (`data/audit.sqlite` for live, `data/paper_audit.sqlite` for paper).
3. THE State_Persistence SHALL NOT hardcode any database file paths as string literals. All database paths SHALL be read exclusively from `LiveContext` fields (`state_db_path`, `audit_db_path`) that are populated from `SystemConfig.storage` during process startup.
4. THE backup directory SHALL be computed as `state_db_path.parent / "backups"` so that live and paper backups reside in separate directories. WHEN the computed backup directory does not exist, THE State_Persistence SHALL create it (including intermediate directories) before the first backup operation.
5. IF `LiveContext.state_db_path` is `None` at State_Persistence construction, THEN THE State_Persistence SHALL raise a `StateError` with a message indicating that the state database path is not configured, preventing the live process from starting without persistence.
6. IF `LiveContext.audit_db_path` is `None` at State_Persistence construction, THEN THE State_Persistence SHALL log a WARNING with `[ORDER.MGMT]` domain tag and disable audit-write operations for the session rather than raising an exception, matching the existing `ExecutionManager` graceful-degradation pattern for missing audit paths.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE position persist (single fill) SHALL complete within 5 milliseconds on average (SQLite WAL write + commit).
2. THE heartbeat batch persist (up to 100 positions) SHALL complete within 50 milliseconds via `asyncio.to_thread()`.
3. THE backup operation SHALL complete within 2 seconds for a database up to 10 MB.
4. THE rehydration SHALL load up to 100 positions within 100 milliseconds at startup.
5. THE query methods (`get_all_positions`, `get_risk_events`, `get_trades`) SHALL return within 10 milliseconds for typical query sizes (up to 1000 rows).

### NFR-2: Reliability

1. THE State_Persistence SHALL never lose an in-memory position update due to a persistence failure. The in-memory `VirtualLedger` is the authority; SQLite is the durable copy.
2. THE system SHALL survive an unclean process termination (kill -9, power loss) and recover to the state of the last successful heartbeat persist or fill persist, whichever is more recent.
3. THE backup rotation SHALL never leave zero backups on disk (always maintain at least 1 until the configured maximum is reached).

### NFR-3: Security

1. THE State_Persistence SHALL NOT log any secret values, API keys, or tokens.
2. THE `live_state.sqlite` path SHALL never be hardcoded — always derived from configuration.

### NFR-4: Test Coverage

1. THE `src/execution/state.py` module SHALL achieve 100% line coverage via `pytest-cov`, as it is part of the Live Order Path critical path (tech_constraints.md §5).
2. ALL tests SHALL use `tmp_path` fixtures for SQLite databases — no test SHALL write to the project's `data/` directory.

---

## Edge Cases & Failure Modes

### EC-1: First Launch (Empty Database)
- `live_state.sqlite` does not exist → `sqlite3.connect()` creates it, `CREATE TABLE IF NOT EXISTS` initializes all schemas, rehydration loads zero positions. Normal startup path.

### EC-2: Crash Between Fill and Persist
- `VirtualLedger.on_fill()` returns updated position, but `StatePersistence.persist_position()` fails (disk error). In-memory ledger has the updated state; on-disk is stale. Next heartbeat or next fill will attempt to re-persist. The reconciliation at next boot (Feature 4.6) catches the discrepancy.

### EC-3: Corrupt Database at Startup
- `integrity_check` fails. Attempt backup restoration. If no valid backup: incident journal + halt. Operator must restore manually or delete the database for a fresh start (requires full reconciliation with broker).

### EC-4: Concurrent SQLite Access (Dual Process)
- Live and paper processes access separate `.sqlite` files. No concurrency issue. However, the `backups/` directory is shared. Backup files are named with trading mode prefix to avoid collision: `live_state_live_YYYYMMDD_HHMMSS.sqlite`, `live_state_paper_YYYYMMDD_HHMMSS.sqlite`.

### EC-5: Strategy Not in State Table
- `get_state()` called for an unregistered strategy → raises `KeyError`. Caller (Feature 5.1) must register the strategy via `register_strategy()` before querying or activating it.

### EC-6: Fill for Unknown Strategy
- `ExecutionManager.on_order_status()` already handles this with auto-creation in `VirtualLedger.on_fill()`. The persistence layer persists whatever the ledger produces. The `strategy_state` table is NOT auto-populated — if a fill arrives for an unregistered strategy, the position is persisted but no lifecycle state exists. Feature 5.1 is responsible for strategy registration.

### EC-7: Backup Directory Missing
- `backups/` directory does not exist → `StatePersistence` creates it via `Path.mkdir(parents=True, exist_ok=True)` before the first backup attempt.

### EC-8: Heartbeat Timer During Shutdown
- The heartbeat timer is cancelled during graceful shutdown. Any in-progress heartbeat persist is allowed to complete (not forcibly killed). After the timer is cancelled, a final heartbeat persist is triggered to flush latest state.

### EC-9: Large Number of Positions (Scale Test)
- 10 strategies × 10 symbols = 100 positions. Heartbeat persist writes 100 `INSERT OR REPLACE` statements in a single transaction. Expected duration: ~10ms. Well within the 50ms budget.

### EC-10: Database Locked (WAL Checkpoint)
- SQLite WAL mode allows concurrent reads during writes. The only writer is `StatePersistence` (single-threaded asyncio). No write contention expected. If a checkpoint stalls, SQLite retries internally.

### EC-11: Invalid State Transition Attempt
- `transition_state("my_strat", from_state="disabled", to_state="active")` → rejected by validation. `StateTransitionError` raised. Caller handles the error. No database mutation occurs.

### EC-12: Strategy Reaches 3rd Isolation
- `isolation_count` incremented to 3. Auto-transition to `disabled` with reason `"max_isolation_count_reached"`. Both `strategy_state` and `strategy_transitions` (audit) updated. CRITICAL log emitted. Strategy's positions remain tracked (risk monitoring continues per execution_live.md §2).

### EC-13: audit.sqlite Unavailable During Transition
- Transition succeeds in `live_state.sqlite`. Audit write to `audit.sqlite` fails. WARNING logged. Transition is NOT rolled back — `live_state.sqlite` is the source of truth for current state; `audit.sqlite` is for historical audit only.

### EC-14: Rehydration with Stale Timestamp Data
- Position's `entry_time` and `last_update_time` are restored from SQLite. These may be hours or days old. This is expected — the timestamps reflect when fills occurred, not when rehydration happened.

### EC-15: Decimal Storage Round-Trip Precision
- `Decimal("100.005")` → stored as `float(100.005)` = `100.005` (REAL in SQLite) → read back as `to_execution_decimal(100.005)` = `Decimal("100.005")` via `Decimal(str(100.005))`. The `str()` path preserves digits for reasonable trading prices. Edge cases: very large quantities (>1e15) or very small prices (<1e-10) may lose precision — these are outside the expected range for equities/futures.

