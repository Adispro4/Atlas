# Requirements Document

## Introduction

Feature 4.2 delivers two infrastructure components for the live trading path: the OrderIdDispenser (centralized, thread-safe order ID allocator with SQLite persistence and TWS seeding) and the AsyncTokenBucketRateLimiter (async token-bucket rate limiter enforcing the 50 msg/sec IBKR outbound message cap). Both components live in `src/gateway/` and are consumed by the Execution Manager (Feature 4.4), Boot Reconciliation (Feature 4.6), and all subsequent live execution features. The OrderIdDispenser is the sole source of order IDs in the system — no other module may generate its own. The rate limiter implements the `RateLimiterProtocol` already defined in Feature 4.1's `gateway.py` and is injected into `IBKRGateway` via the existing constructor parameter.

---

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `tech_constraints.md` | PRIMARY | §1 Decimal precision boundary (not directly used but establishes the pattern), §2 async execution & thread safety (threading.Lock exception for dispensers per #13, token-bucket rate limiter, 50 msg/sec cap, single event loop), §3 import security, §4 dependency management, §5 test coverage (100% for live order path), §9 prohibition table (never reuse/recycle order IDs) |
| `execution_live.md` | PRIMARY | §6 Order ID allocation & write-ahead guarantee (OrderIdDispenser seeding, `max(persisted + 1, TWS)`, 3-ID bracket allocation, NEVER reuse), §9 Risk Gate #10 (rate limiter queues — wait, don't reject), §11 order audit schema (order_id column), §3 kill switch (emergency orders bypass limiter) |
| `contracts.md` | PRIMARY | §1 OOP principles (constructor injection, composition, no global singletons, max depth 2), §4 signal contract (bracket metadata requiring 3 consecutive IDs), §10 virtual ledger (order_id references) |
| `architecture.md` | PRIMARY | §2 project layout (`src/gateway/order_ids.py`, `src/gateway/rate_limiter.py`), §3 module responsibilities (gateway package owns order IDs and rate limiter), §4 cross-contamination prevention (gateway MUST NOT import from backtest or execution), §9 `__all__` exports |
| `data_pipeline.md` | SECONDARY | §6 RequestIdDispenser pattern (reference implementation in `src/core/request_ids.py` — same lock pattern, independent implementation) |
| `product_requirements.md` | SECONDARY | GW-07 (50 msg/sec outbound rate limiter), GW-08 (centralised order ID dispenser with persistence) |
| `spec_generation_framework.md` | GOVERNANCE | §1–§10 full framework compliance |
| `position_sizing_evaluation.md` | NOT APPLICABLE | Research-side sizing — no live order path interaction |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| **#3** | Rate Limiter Parameters | **RESOLVED BY THIS FEATURE** | Bucket size = 50 tokens (matching `config.ibkr.outbound_msg_rate_limit`). Refill rate = 50 tokens/second (one token per 1/rate seconds, continuous refill). Empty bucket behavior = QUEUE (block callers via `await`, never reject) per Risk Gate #10 mandate. Fairness = FCFS with optional priority parameter (higher value = higher priority). Queue depth monitoring: log WARNING when pending waiters exceed configurable threshold (default 25). Emergency bypass: kill switch path skips the limiter entirely. |
| **#13** | Lock in ID Dispensers — Threading | **RESOLVED BY THIS FEATURE** | `threading.Lock` is acceptable for OrderIdDispenser. It protects an atomic counter, not application-level shared state. The code includes the mandated comment: `# threading.Lock acceptable here: protects atomic counter, not application state (see tech.md §2 exception)`. The lock is required because the dispenser is seeded from the ibapi callback thread (`nextValidId()`) and allocated from the asyncio thread. |
| **#15** | DI Application Context — LiveContext | **ALREADY RESOLVED by 4.1** | `LiveContext` exists at `src/core/context.py`. This feature adds `order_id_dispenser` and `rate_limiter` as new optional fields on `LiveContext` so downstream consumers (4.4, 4.6, 5.x) receive them via the existing injection pattern. |
| **#20** | Universe Strategy Support | **GUARD RAIL** | `allocate(count=1)` is general-purpose. The `count` parameter accepts any positive integer, not just 1 or 3. Phase 8 universe strategies that submit non-bracket orders will call `allocate(count=1)` — no special casing needed. |
| **#28** | CLI Module Extraction | **ALREADY RESOLVED by 4.1** | `src/cli/` extraction completed in Feature 4.1. No impact on this feature. |

**Issues evaluated but not relevant**: #1 (engine dispatch — 5.1), #2 (capital weights — 5.2), #4 (strategy state table — 4.5), #5 (synthetic flag — resolved), #6 (regime_context — 5.3), #7 (on_fill — 4.4), #8 (gap-fill ordering — 4.3), #9 (multi-strategy netting — 4.6), #10 (Zipline compat — resolved), #11 (_atr — resolved), #12 (drawdown config — resolved), #14 (dual timing — 5.1), #16–#19 (backtest features), #21–#27 (backtest/research features — complete or not relevant).

---

## Audit & Backlog Cross-Reference

### Audit Notes

| Entry | Relevance | How Addressed |
|---|---|---|
| Track C (C-01): `src/live/` split into `src/gateway/` + `src/execution/` | DIRECTLY RELEVANT | Feature 4.2 files go in `src/gateway/` (order_ids.py, rate_limiter.py) per the split. `src/execution/` is the consumer (Feature 4.4). |
| Track B (B-001): 8 execution error codes added to `IBKR_ERROR_CLASSIFICATION` | RELEVANT | Error code 10147 (OrderId in use → HALT) is already classified as fatal with `action="halt"`. The OrderIdDispenser's monotonic allocation and self-healing seed make this error structurally impossible — but if it ever fires, the gateway's error routing handles it. |
| Track A (A-001): import-linter contracts configured | RELEVANT | New files in `src/gateway/` are covered by the existing `gateway_independence` import-linter contract. No new contract needed. |
| Track C (C-09): `call_soon_threadsafe` scoped exception for kill switch | RELEVANT | The rate limiter does NOT use `call_soon_threadsafe`. Kill switch emergency path bypasses the limiter by calling `EClient.reqGlobalCancel()` directly (already implemented in gateway.py `_enqueue_kill_signal`). The limiter is only involved in normal outbound flow. |

### Review Backlog

| Item | Relevance | Resolution |
|---|---|---|
| Track A/B T2: mypy strict mode (371 errors) | TANGENTIALLY RELEVANT | New code in this feature will have full type annotations. Existing mypy debt is not addressed here. |
| Feature 4.1 T2: `uv` migration | NOT BLOCKING | Environment migration is separate from feature delivery. Feature 4.2 code works in any Python 3.12+ environment. |
| All other open T2/T3 items | NOT APPLICABLE | Open items concern backtest modules, correlation coverage, and CLI re-exports — none touch gateway infrastructure. |

---

## Glossary

- **OrderIdDispenser**: Thread-safe, monotonically increasing counter that allocates unique order IDs for all outbound `placeOrder()` calls. Persisted to SQLite and seeded from TWS on connection.
- **AsyncTokenBucketRateLimiter**: Async rate limiter implementing the token-bucket algorithm, enforcing the IBKR 50 msg/sec outbound message cap. Callers `await acquire()` before each outbound EClient method call.
- **Token_Bucket**: A rate-limiting algorithm where tokens are added at a fixed rate (refill) up to a maximum (capacity). Each outbound message consumes one token. When empty, callers wait until a token is available.
- **TWS_Seed**: The `nextValidId` value received from TWS/IB Gateway during the connection handshake. Represents the next safe order ID that TWS will accept.
- **Self_Healing_Seed**: The startup formula `max(persisted_last_id + 1, nextValidId_from_TWS)` that ensures no ID collision even after crash recovery, TWS restarts, or manual order submissions via the TWS UI.
- **Write_Ahead_Guarantee**: The rule that an order ID must be persisted to SQLite BEFORE the corresponding `placeOrder()` call is transmitted to TWS. If a crash occurs between persist and transmit, the ID is burned (safe) — no orphan order exists on the exchange.
- **Bracket_Allocation**: Atomic allocation of 3 consecutive order IDs (parent + take-profit child + stop-loss child) for bracket order submission.
- **RateLimiterProtocol**: The `Protocol` class already defined in `src/gateway/gateway.py` that requires `async def acquire(self) -> None`. The rate limiter must satisfy this protocol.
- **LiveContext**: The frozen dataclass in `src/core/context.py` bundling shared Phase 4 infrastructure dependencies for constructor injection.
- **Priority_Queue**: Internal ordering within the rate limiter where higher-priority callers are served before lower-priority callers when multiple callers are waiting for tokens.
- **Per_Strategy_Priority**: An operator-configurable integer value (default 0) assigned to each strategy that determines the order in which that strategy's outbound messages are served when the rate limiter is congested. The rate limiter does not know about strategies — it receives the priority value from the caller. The mapping from strategy name to priority is a configuration concern resolved by the execution layer (Feature 4.4).

---

## Requirements

### Requirement 1: Order ID Allocation — Monotonic, Thread-Safe Counter

**User Story:** As the execution manager, I want a centralized order ID allocator that guarantees unique, monotonically increasing IDs, so that no two orders ever share the same ID and TWS never rejects an order due to ID collision.

#### Acceptance Criteria

1. THE OrderIdDispenser SHALL allocate order IDs as strictly monotonically increasing positive integers (>= 1) starting from a configurable seed value provided via constructor parameter, where the seed value MUST be >= 1. IF the constructor seed value is less than 1, THE OrderIdDispenser SHALL raise a `ValueError` before any state is initialized.
2. THE OrderIdDispenser SHALL use `threading.Lock` to ensure thread-safe access from both the ibapi callback thread and the asyncio event loop thread.
3. WHEN `allocate(count=N)` is called with `count >= 1`, THE OrderIdDispenser SHALL return a tuple of N consecutive integers and advance the internal counter by N atomically within a single lock acquisition.
4. IF `allocate()` is called with `count < 1`, THEN THE OrderIdDispenser SHALL raise a `ValueError` immediately without modifying the internal counter.
5. THE OrderIdDispenser SHALL be the sole source of order IDs in the system — no strategy, execution module, or other component may generate order IDs independently (GW-08), enforced by import-linter contracts and code review.
6. THE OrderIdDispenser SHALL never reuse or recycle a previously allocated ID, even across process restarts — every returned ID SHALL be strictly greater than all previously returned IDs from any prior invocation within the same or any prior process instance.

---

### Requirement 2: TWS Seeding — Self-Healing Startup

**User Story:** As the live trading process, I want the order ID dispenser to safely initialize from both its SQLite persistence and the TWS `nextValidId()` callback, so that IDs are always valid even after crashes, TWS restarts, or manual TWS UI order submissions.

#### Acceptance Criteria

1. WHEN `seed(next_valid_id)` is called with a positive integer (`next_valid_id >= 1`), THE OrderIdDispenser SHALL set its internal counter to `max(current_next_id, next_valid_id)` under the lock, ensuring the counter never decreases.
2. WHEN the process starts and loads a persisted last ID of P from SQLite, AND TWS reports `nextValidId` of T, THE OrderIdDispenser SHALL initialize to `max(P + 1, T)`.
3. WHEN `seed()` is called multiple times (e.g., after reconnection), THE OrderIdDispenser SHALL apply the same `max()` formula, guaranteeing that the internal counter value after each `seed()` call is greater than or equal to the counter value before the call.
4. IF TWS reports a `nextValidId` lower than the persisted value, THEN THE OrderIdDispenser SHALL use the persisted value (the higher one), log a WARNING including both the TWS-reported value and the persisted value, and continue operation.
5. IF `seed()` is called with a value that is not a positive integer (less than 1, non-integer, or non-numeric), THEN THE OrderIdDispenser SHALL raise a `ValueError` with a message indicating the invalid seed value.
6. IF TWS reports a `nextValidId` higher than the current counter (indicating IDs were consumed externally, e.g., via the TWS UI during downtime), THEN THE OrderIdDispenser SHALL advance the counter to the TWS-reported value and log an INFO message including both the previous counter value and the new TWS-reported value.

---

### Requirement 3: SQLite Persistence — Crash Recovery

**User Story:** As the system operator, I want order IDs to survive process restarts so that the write-ahead guarantee is maintained and no ID collision occurs after recovery.

#### Acceptance Criteria

1. THE OrderIdDispenser SHALL persist the highest allocated order ID to `live_state.sqlite` after every `allocate()` call via a synchronous SQLite commit (autocommit or explicit `conn.commit()` returning before the method returns), ensuring the persisted value reflects the final ID in multi-ID blocks (e.g., for `allocate(count=3)` returning `(100, 101, 102)`, the persisted value is `102`).
2. THE OrderIdDispenser SHALL create the persistence table (`order_id_state`) on first use if it does not exist, using `CREATE TABLE IF NOT EXISTS`, with the following schema: a single-row table containing at minimum an integer column for the last allocated ID and a text column for the timestamp of the last update. The table SHALL be maintained as a single row that is updated (not appended) on every allocation.
3. THE OrderIdDispenser SHALL configure the SQLite connection with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL` on every connection open, consistent with the project's existing crash-resilience convention (SR-06).
4. WHEN the process starts, THE OrderIdDispenser SHALL load the last persisted ID from SQLite and initialize accordingly (per Requirement 2).
5. IF the persistence table is empty (first-ever run), THEN THE OrderIdDispenser SHALL rely solely on the TWS seed value.
6. IF the SQLite database file does not exist at startup (deleted while process was down), THEN THE OrderIdDispenser SHALL create the database file and persistence table fresh and rely solely on the TWS seed value for initialization.
7. THE OrderIdDispenser SHALL accept the SQLite database path as a `pathlib.Path` via constructor injection (not a hardcoded path), supporting dual-process isolation (live_state.sqlite vs paper_state.sqlite per architecture.md §1).
8. IF a SQLite write fails during `allocate()`, THEN THE OrderIdDispenser SHALL log an ERROR with the exception details via `[SYSTEM.CORE]` domain tag and continue operation — the in-memory counter remains authoritative, and the next successful `allocate()` call SHALL persist the then-current counter value, closing any persistence gap from the prior failure.
9. THE OrderIdDispenser SHALL use parameterized queries (`?` placeholders) for ALL SQLite operations — never string interpolation or f-string formatting — to establish the correct pattern for the live state database consumed by Features 4.5 and 4.6.

---

### Requirement 4: Bracket ID Allocation — Atomic Multi-ID Blocks

**User Story:** As the execution manager constructing bracket orders, I want to atomically allocate 3 consecutive IDs (parent + take-profit + stop-loss) so that the bracket group uses sequential IDs and no interleaving occurs.

#### Acceptance Criteria

1. WHEN `allocate(count=3)` is called, THE OrderIdDispenser SHALL return a tuple of exactly 3 consecutive ascending integers (e.g., `(100, 101, 102)`) in a single atomic operation, where the first element is the lowest ID and the last element is the highest.
2. THE OrderIdDispenser SHALL hold the lock for the entire multi-ID allocation — no other thread can allocate between the first and last ID in the block.
3. WHEN a multi-ID allocation completes, THE OrderIdDispenser SHALL persist the highest allocated ID (last element in the block) to SQLite via a synchronous write before the `allocate()` method returns to the caller, ensuring the write-ahead guarantee holds even if the caller crashes immediately after receiving the tuple.
4. WHEN `allocate(count=1)` is called (non-bracket order), THE OrderIdDispenser SHALL return a single-element tuple `(N,)`.
5. WHEN `allocate(count=N)` is called with any `N >= 2`, THE OrderIdDispenser SHALL apply the same atomic lock-held, consecutive-allocation, and persist-before-return behavior as `count=3` — the bracket case is not special-cased; any positive count follows the same code path.

---

### Requirement 5: Token-Bucket Rate Limiter — Core Algorithm

**User Story:** As the gateway, I want an async rate limiter that enforces the IBKR 50 msg/sec outbound cap using a token-bucket algorithm, so that the system never exceeds the broker's rate limit and triggers throttling or disconnection.

#### Acceptance Criteria

1. THE AsyncTokenBucketRateLimiter SHALL implement the `RateLimiterProtocol` defined in `src/gateway/gateway.py` (satisfying `isinstance(limiter, RateLimiterProtocol)` at runtime).
2. THE AsyncTokenBucketRateLimiter SHALL initialize with a configurable `capacity` (maximum tokens, integer >= 1) and `refill_rate` (tokens per second, numeric > 0), both defaulting to `config.ibkr.outbound_msg_rate_limit` (50). The token count SHALL start at `capacity` (a full bucket).
3. IF `capacity` is less than 1 or `refill_rate` is less than or equal to 0 at construction, THEN THE AsyncTokenBucketRateLimiter SHALL raise a `ValueError` before any state is allocated.
4. WHEN `acquire()` is called and a token is available (token count >= 1.0), THE AsyncTokenBucketRateLimiter SHALL consume one token and return immediately.
5. WHEN `acquire()` is called and no token is available (token count < 1.0), THE AsyncTokenBucketRateLimiter SHALL block the caller (via `await`) until a token becomes available — it SHALL NOT reject the request (Risk Gate #10: QUEUE, don't reject).
6. THE AsyncTokenBucketRateLimiter SHALL refill tokens lazily on each `acquire()` call by computing `elapsed_seconds * refill_rate` (where `elapsed_seconds` is measured from a monotonic clock source to avoid wall-clock drift), adding the result to the current token count, and clamping to `capacity`.
7. IF an `asyncio.CancelledError` is raised while a caller is waiting for a token, THEN THE AsyncTokenBucketRateLimiter SHALL remove that caller from the wait queue without consuming a token and without corrupting the state of remaining waiters.
8. THE AsyncTokenBucketRateLimiter SHALL be purely asyncio-based (no `threading.Lock`, no `threading.Event`) — it is accessed exclusively from the asyncio event loop thread.
9. THE AsyncTokenBucketRateLimiter SHALL support a `close()` method that marks the limiter as shut down. IF `acquire()` is called after `close()` has been invoked, THEN the limiter SHALL raise a `RuntimeError` immediately without entering the wait queue.

---

### Requirement 6: Rate Limiter — Per-Strategy Priority Support

**User Story:** As the system operator, I want to configure per-strategy priority levels for rate limiter access so that I can ensure time-sensitive operations (e.g., cancel orders, strategy exits) are served before lower-priority bulk requests when the rate limiter is congested, while defaulting to pure FCFS when no priorities are configured.

#### Acceptance Criteria

1. THE AsyncTokenBucketRateLimiter SHALL accept an optional `priority: int` keyword-only parameter on the `acquire()` method, defaulting to `0`.
2. WHEN multiple callers are blocked waiting for a token (bucket empty), THE AsyncTokenBucketRateLimiter SHALL grant the next available token to the caller with the highest `priority` value first, breaking ties by arrival order (FIFO within equal priority).
3. THE `acquire()` method SHALL remain compatible with the `RateLimiterProtocol` signature (`async def acquire(self) -> None`) by making `priority` a keyword-only argument with a default.
4. WHEN no callers are blocked (token immediately available), THE AsyncTokenBucketRateLimiter SHALL grant the token immediately regardless of the `priority` value.
5. THE default priority for all callers SHALL be `0`. WHEN no caller specifies a priority (all use the default), the rate limiter SHALL behave as pure FCFS — identical to a system with no priority feature.
6. THE priority value for each strategy's outbound messages SHALL be configurable by the operator via `config.yaml → capital.strategy_weights` or a future per-strategy config section. The execution layer (Feature 4.4) is responsible for reading the configured priority and passing it to `acquire()` — the rate limiter itself does not read config or know about strategies.
7. THE priority system SHALL use integer values where `0` = default (no priority advantage), and higher positive integers = higher priority. Negative values are permitted and mean lower-than-default priority. The range is unbounded — no artificial cap.
8. THE rate limiter SHALL NOT implement starvation prevention (e.g., priority aging or promotion). With ≤10 strategies at 50 tokens/sec and priorities as an operator-configured policy, starvation is an operator decision, not a system defect. If the operator assigns all strategies priority 0 (the default), FCFS is the natural outcome.

---

### Requirement 7: Rate Limiter — Queue Depth Monitoring

**User Story:** As the system operator, I want to be alerted when the rate limiter's pending queue grows excessively, so that I can detect sustained overload conditions before they cascade into execution delays.

#### Acceptance Criteria

1. THE AsyncTokenBucketRateLimiter SHALL track the number of callers currently waiting for tokens as a non-negative integer counter, incrementing when a caller begins an `await` for a token and decrementing when a caller either receives a token or is cancelled.
2. WHEN a caller begins waiting AND the pending count transitions from at-or-below the configurable queue depth threshold (constructor parameter `queue_depth_threshold`, default: 25) to above it, THE AsyncTokenBucketRateLimiter SHALL log exactly one WARNING with the current pending count and the configured threshold value via the `[SYSTEM.CORE]` domain tag. No further WARNING SHALL be logged while the pending count remains above the threshold. The warning SHALL be re-armed (eligible to fire again) only when the pending count drops to or below the threshold.
3. THE AsyncTokenBucketRateLimiter SHALL expose a `pending_count` read-only property returning the current number of waiting callers as a non-negative `int`.
4. THE AsyncTokenBucketRateLimiter SHALL expose a `tokens_available` read-only property returning the current token count as a `float` in the range `[0.0, capacity]`, where `capacity` is the configured maximum token count.

---

### Requirement 8: Rate Limiter — Emergency Bypass

**User Story:** As the kill switch handler, I want emergency orders (e.g., `reqGlobalCancel`) to bypass the rate limiter entirely, so that kill switch activation is never delayed by rate limit congestion.

#### Acceptance Criteria

1. THE IBKRGateway's kill switch path (`_enqueue_kill_signal`) SHALL call `EClient.reqGlobalCancel()` directly without invoking the rate limiter — this is already implemented in Feature 4.1's gateway.py.
2. THE AsyncTokenBucketRateLimiter SHALL NOT be involved in emergency liquidation order flow — the execution layer (Feature 4.4) is responsible for determining when to bypass the limiter for emergency orders.
3. THE design SHALL document that the emergency bypass is a property of the CALLER (execution layer decides to skip the limiter), not of the limiter itself — the limiter has no concept of "emergency mode."

---

### Requirement 9: LiveContext Integration

**User Story:** As a Phase 4 developer, I want the OrderIdDispenser and rate limiter available on `LiveContext` so that downstream features (4.4, 4.6, 5.x) can access them via the standard dependency injection pattern.

#### Acceptance Criteria

1. THE LiveContext frozen dataclass SHALL be extended with two new optional fields: `order_id_dispenser: OrderIdDispenser | None = None` and `rate_limiter: RateLimiterProtocol | None = None`, placed after all existing optional fields to preserve positional construction compatibility with callers that use positional arguments.
2. THE new field type annotations SHALL use `TYPE_CHECKING`-guarded imports (within the existing `if TYPE_CHECKING:` block in `src/core/context.py`) for both `OrderIdDispenser` (from `src/gateway/order_ids`) and `RateLimiterProtocol` (from `src/gateway/gateway`), so that no runtime import from `src/gateway/` is introduced in `src/core/` and the existing `from __future__ import annotations` enables string-based evaluation of these type references.
3. THE new fields SHALL default to `None`, such that all existing call sites that construct LiveContext with only `config`, `janus_queue`, and `request_id_dispenser` (or any subset of previously-available fields) continue to work without modification — verified by running the full existing test suite with zero failures and zero changes to existing test files.
4. THE new fields SHALL be frozen (immutable) like all other LiveContext fields — any attempt to reassign `order_id_dispenser` or `rate_limiter` after construction SHALL raise `dataclasses.FrozenInstanceError`.
5. WHEN the Feature 4.2 boot sequence in `live.py` constructs the LiveContext, it SHALL instantiate the `OrderIdDispenser` and `AsyncTokenBucketRateLimiter` and pass them as the `order_id_dispenser` and `rate_limiter` fields respectively, before passing the context to `IBKRGateway` or any downstream consumer.
6. IF a downstream consumer accesses `context.order_id_dispenser` or `context.rate_limiter` and the field is `None` (because the feature providing the concrete instance has not yet been wired), THEN the consumer SHALL treat this as a missing dependency and raise an appropriate error rather than proceeding with `None`.

---

### Requirement 10: Gateway Package Integration

**User Story:** As a consumer of the gateway package, I want `OrderIdDispenser` and `AsyncTokenBucketRateLimiter` exported from `src/gateway/__init__.py` so that they are accessible via the standard import path.

#### Acceptance Criteria

1. THE `src/gateway/__init__.py` SHALL export `OrderIdDispenser` and `AsyncTokenBucketRateLimiter` in its `__all__` list, alphabetically sorted.
2. THE `src/gateway/order_ids.py` SHALL define its own `__all__` containing `OrderIdDispenser`.
3. THE `src/gateway/rate_limiter.py` SHALL define its own `__all__` containing `AsyncTokenBucketRateLimiter`.
4. THE new modules SHALL NOT import from `src/backtest/` or `src/execution/` (cross-contamination prevention per architecture.md §4).

---

### Requirement 11: Error Code 10147 Structural Prevention

**User Story:** As the system safety architect, I want the OrderIdDispenser's monotonic allocation to make IBKR error code 10147 ("OrderId already in use") structurally impossible, so that the HALT escalation for this error never fires in practice.

#### Acceptance Criteria

1. THE OrderIdDispenser SHALL guarantee that no ID is ever allocated twice within a single process lifetime, verified by the monotonic counter and atomic lock.
2. THE self-healing seed formula (`max(persisted + 1, TWS_seed)`) SHALL guarantee that no ID allocated by a previous process instance is re-allocated by the current instance.
3. IF error 10147 is ever received despite these guarantees, THEN the existing error routing in `gateway.py` SHALL handle it as `fatal` with `action="halt"` (already classified in `IBKR_ERROR_POLICIES`).
4. THE design SHALL include a unit test that verifies the monotonic guarantee across 10,000 allocations from concurrent threads.

---

## Non-Functional Requirements

### NFR-1: Performance — Rate Limiter Latency

THE AsyncTokenBucketRateLimiter SHALL add no more than 1ms of overhead per `acquire()` call when tokens are immediately available (no waiting). The overhead is measured as wall-clock time from `acquire()` entry to return, excluding any await suspension.

### NFR-2: Performance — OrderIdDispenser Allocation Speed

THE OrderIdDispenser SHALL complete a single `allocate(count=1)` call (including SQLite persist) within 5ms on a standard SSD-backed system. Lock contention is the primary bottleneck — the lock hold time SHALL be minimized by performing the SQLite write outside the lock where safe.

### NFR-3: Test Coverage — 100% for Live Order Path

THE OrderIdDispenser and AsyncTokenBucketRateLimiter SHALL achieve 100% line coverage via `pytest-cov`, as mandated by `tech_constraints.md` §5 for the live order path. All branches (success, failure, edge cases) SHALL be covered.

### NFR-4: Cross-Platform Compatibility

Both components SHALL operate identically on Windows and Linux. SQLite database paths SHALL use `pathlib.Path`. No OS-specific code without `sys.platform` guards.

### NFR-5: Dual-Process Isolation

Both components SHALL support dual-process deployment (live + paper running simultaneously). The OrderIdDispenser SHALL accept its SQLite path via constructor injection, allowing separate `live_state.sqlite` and `paper_state.sqlite` databases per architecture.md §1.

### NFR-6: Zero External Dependencies

Neither component SHALL introduce new external dependencies beyond what is already in the project's dependency list. The rate limiter uses only `asyncio` stdlib. The dispenser uses only `threading` and `sqlite3` stdlib modules.

---

## Edge Cases & Failure Modes

### OrderIdDispenser

| Edge Case | Expected Behavior |
|---|---|
| First-ever run (no SQLite table, no persisted ID) | Create table, rely solely on TWS seed from `nextValidId()` |
| TWS seed lower than persisted value | Use persisted value (higher), log WARNING |
| TWS seed higher than persisted value (manual orders via TWS UI consumed IDs) | Use TWS seed (higher), log INFO |
| `allocate(count=0)` | Raise `ValueError` |
| `allocate(count=-1)` | Raise `ValueError` |
| SQLite write failure (disk full, permissions) | Log ERROR, continue with in-memory counter. Next successful write restores persistence. |
| SQLite database file missing at startup (deleted while process was down) | Create fresh table, rely on TWS seed |
| Concurrent allocation from asyncio thread + ibapi seed from callback thread | Lock serializes access — no data race |
| Very large count (e.g., `allocate(count=1000)`) | Valid — returns 1000 consecutive IDs. No arbitrary limit. |
| Process crash between SQLite persist and `placeOrder()` | ID burned (persisted but never transmitted). Safe — TWS never saw the order. On restart, self-healing seed skips past burned IDs. |
| `seed()` called before any `allocate()` | Sets initial counter. Normal startup path. |
| `seed()` called after allocations (reconnection scenario) | `max()` formula preserves all previously allocated IDs. Counter may jump forward if TWS advanced. |

### AsyncTokenBucketRateLimiter

| Edge Case | Expected Behavior |
|---|---|
| Burst of 50 messages at once (full bucket consumed) | All 50 proceed immediately. 51st caller waits ~20ms for next token. |
| Sustained 60 msg/sec for 10 seconds | First 50 proceed immediately. Remaining 10/sec queue, each waiting ~20ms. No rejections. |
| Single message after long idle (bucket fully refilled) | Immediate proceed. Bucket refilled to capacity during idle. |
| `acquire()` called after `close()` (if limiter is shut down) | Raise an appropriate error (not silently succeed). |
| Zero or negative capacity configured | Raise `ValueError` at construction time. |
| Zero or negative refill rate configured | Raise `ValueError` at construction time. |
| Multiple equal-priority waiters (including default priority=0) | FCFS ordering preserved among same-priority callers. When all strategies use default priority (the common case), the system operates as pure FCFS. |
| Priority inversion (low-priority caller arrived first, high-priority arrives while waiting) | High-priority caller is served first when next token becomes available. This is intentional operator-configured behavior, not a bug. |
| `asyncio.CancelledError` while waiting for a token | Waiter is removed from the queue cleanly. No token is consumed. No deadlock. |
| Queue depth exceeds threshold | WARNING logged once per crossing (not on every subsequent acquire). Resets when depth drops below threshold. |

---

## Acceptance Criteria Summary

| ID | Criterion | Traces To |
|---|---|---|
| AC-1 | OrderIdDispenser allocates monotonically increasing IDs verified across 10,000 concurrent allocations | Req 1, Req 11 |
| AC-2 | `allocate(count=3)` returns exactly 3 consecutive IDs atomically with no interleaving | Req 4 |
| AC-3 | Self-healing seed: `max(persisted + 1, TWS_seed)` verified for all four seed-vs-persist orderings | Req 2 |
| AC-4 | SQLite persistence survives simulated process restart (write, reload, verify counter continues) | Req 3 |
| AC-5 | AsyncTokenBucketRateLimiter satisfies `isinstance(limiter, RateLimiterProtocol)` | Req 5 |
| AC-6 | 50 concurrent `acquire()` calls proceed immediately (full bucket); 51st waits | Req 5 |
| AC-7 | Higher-priority callers (operator-configured per-strategy) are served before lower-priority callers when tokens are scarce; pure FCFS when all priorities are default (0) | Req 6 |
| AC-8 | Queue depth WARNING logged when pending count exceeds threshold | Req 7 |
| AC-9 | `CancelledError` during `acquire()` wait removes waiter cleanly without leaking tokens | Edge Case |
| AC-10 | LiveContext extended with `order_id_dispenser` and `rate_limiter` fields; existing tests pass unchanged | Req 9 |
| AC-11 | `OrderIdDispenser` and `AsyncTokenBucketRateLimiter` importable from `src.gateway` | Req 10 |
| AC-12 | No imports from `src/backtest/` or `src/execution/` in new modules | Req 10 |
| AC-13 | 100% line coverage for both modules | NFR-3 |
| AC-14 | `allocate(count=0)` raises `ValueError` | Req 1 |
| AC-15 | SQLite write failure logs ERROR and does not crash the dispenser | Req 3 |
| AC-16 | Rate limiter constructed with `capacity <= 0` raises `ValueError` | Req 5 |
| AC-17 | `acquire()` after `close()` raises `RuntimeError` | Req 5 |
| AC-18 | All SQLite operations use parameterized queries (`?` placeholders) | Req 3 |
