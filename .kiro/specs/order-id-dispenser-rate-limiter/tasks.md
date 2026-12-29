# Implementation Plan: Order ID Dispenser & Rate Limiter (Feature 4.2)

## Overview

Leaf-first implementation of the Order ID Dispenser and Async Token-Bucket Rate Limiter, two infrastructure components for the live trading path. Layer 1 builds the `OrderIdDispenser` in `src/gateway/order_ids.py` — a thread-safe, monotonically increasing order ID allocator with SQLite persistence, TWS seeding via `max(persisted + 1, TWS_nextValidId)`, and multi-ID atomic allocation for bracket orders. It follows the same `threading.Lock` pattern as the existing `RequestIdDispenser` in `src/core/request_ids.py`, adding crash recovery and self-healing seed. Unit tests cover all allocation logic, seeding, persistence, edge cases, and concurrent thread access (10,000 allocations verifying monotonicity per Req 11). Property-based tests (Hypothesis) validate Properties 1–5 from the design document: Monotonic Allocation Under Concurrency (P1), Consecutive Block Integrity (P2), Invalid Input Rejection (P3 — dispenser portion), Seed Monotonicity (P4), and Persistence Round-Trip (P5). Layer 2 builds the `AsyncTokenBucketRateLimiter` in `src/gateway/rate_limiter.py` — an asyncio-only token-bucket rate limiter with priority-based queuing via `heapq`, lazy refill from `time.monotonic()`, queue depth monitoring with hysteresis, and clean shutdown. It implements the `RateLimiterProtocol` already defined in `src/gateway/gateway.py`. Unit tests cover token consumption, refill, priority ordering, cancellation, queue depth warnings, and post-close rejection. Property-based tests validate Properties 3 (limiter portion), 6–9: Token Count Invariant (P6), Token Consumption and Refill (P7), Cancellation Safety (P8), and Priority Ordering (P9). Layer 3 wires both components into the existing infrastructure: extends `LiveContext` in `src/core/context.py` with two new `TYPE_CHECKING`-guarded optional fields (`order_id_dispenser`, `rate_limiter`), updates `src/gateway/__init__.py` exports, and modifies `live.py`'s `_run_gateway()` boot sequence to create both components and pass them to `LiveContext` and `IBKRGateway`. Layer 4 runs the full verification gate: complete test suite, 100% coverage on both new modules, `ruff check`, and `import-linter` compliance.

## Tasks

- [x] 1. Layer 1 — OrderIdDispenser (leaf module, zero async dependencies)
  - [x] 1.1 Implement `OrderIdDispenser` class in `src/gateway/order_ids.py`
    - Create `src/gateway/order_ids.py` with the full `OrderIdDispenser` class per the design document
    - Constructor: accept `db_path: Path` and `start_id: int = 1`, validate `start_id >= 1` (raise `ValueError`), create parent directory, call `_init_db()` and `_load_persisted_state()`
    - `_init_db()`: create `order_id_state` single-row table with `CHECK (id = 1)` constraint, set `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`
    - `_load_persisted_state()`: load last persisted ID, apply `max(persisted + 1, start_id)` under lock, log at INFO via `[SYSTEM.CORE]` domain tag
    - `seed(next_valid_id: int)`: validate positive integer, apply `max(current, next_valid_id)` under lock, log WARNING if TWS value lower, log INFO if TWS value advances counter
    - `allocate(count: int = 1)`: validate `count >= 1`, hold lock for counter increment only, persist OUTSIDE lock via `_persist()`, return `tuple[int, ...]` of consecutive IDs
    - `_persist(last_allocated_id: int)`: `INSERT OR REPLACE` on `id=1` row with parameterized queries (`?` placeholders), catch `sqlite3.Error | OSError` and log ERROR without crashing
    - Read-only properties: `last_allocated_id -> int | None`, `next_id -> int` (both thread-safe under lock)
    - Module-level `__all__ = ["OrderIdDispenser"]`
    - Include mandated comment: `# threading.Lock acceptable here: protects atomic counter, not application state (see tech.md §2 exception)`
    - Add comment above `_TABLE_NAME`: f-string interpolation for table name (class constant) is safe — value parameters use `?` placeholders per Req 3 AC-9
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, 4.1, 4.2, 4.3, 4.4, 4.5, 10.2, 11.1, 11.2_
    - **Files Modified**: `src/gateway/order_ids.py`
    - **Dependencies**: None (leaf module — uses only stdlib: `threading`, `sqlite3`, `pathlib`, `logging`)
    - **Testing Criteria**: `ruff check src/gateway/order_ids.py`
    - **Estimated Complexity**: High

  - [x] 1.2 Write unit tests for `OrderIdDispenser`
    - Create `tests/unit/gateway/test_order_ids.py`
    - Test constructor: `start_id=1` succeeds, `start_id=0` raises `ValueError`, `start_id=-5` raises `ValueError`
    - Test `allocate(count=1)` returns single-element tuple `(N,)` and advances counter by 1
    - Test `allocate(count=3)` returns 3 consecutive ascending IDs as tuple `(N, N+1, N+2)`
    - Test `allocate(count=0)` raises `ValueError` without modifying counter
    - Test `allocate(count=-1)` raises `ValueError` without modifying counter
    - Test `allocate(count=1000)` returns 1000 consecutive IDs (no arbitrary limit)
    - Test `seed()` with value higher than counter advances counter
    - Test `seed()` with value lower than counter keeps counter unchanged + logs WARNING
    - Test `seed()` with value equal to counter keeps counter unchanged
    - Test `seed()` with non-positive integer raises `ValueError`
    - Test `seed()` with non-integer type raises `ValueError`
    - Test `seed()` called multiple times (reconnection scenario) applies `max()` each time
    - Test `seed()` called before any `allocate()` sets initial counter
    - Test `seed()` called after allocations preserves all previously allocated IDs
    - Test SQLite persistence: `allocate()` → reload from same DB → counter continues from persisted value + 1
    - Test SQLite persistence after multi-ID block: `allocate(count=3)` persists the highest ID in the block
    - Test first-ever run with empty DB: no table, relies on `start_id`
    - Test DB file missing at startup: creates fresh table, uses `start_id`
    - Test self-healing seed formula: `max(persisted + 1, TWS_seed)` for all four orderings (TWS > persisted, TWS < persisted, TWS == persisted, TWS == persisted + 1)
    - Test SQLite write failure: monkeypatch `sqlite3.connect` to raise `sqlite3.Error`, verify allocator continues with in-memory counter and logs ERROR
    - Test next successful allocate after SQLite failure restores persistence
    - Test `last_allocated_id` returns `None` when no allocation has occurred and `start_id=1`
    - Test `last_allocated_id` returns `None` on fresh dispenser with `start_id=100` when no allocate() has been called (verifies _has_allocated flag, not just counter check)
    - Test `last_allocated_id` returns persisted value when dispenser is loaded from a DB with persisted state (verifies _has_allocated set on persist load)
    - Test `last_allocated_id` returns highest allocated ID after allocations
    - Test `next_id` property returns the next ID that will be allocated
    - Test all SQLite operations use parameterized queries (verified by code inspection in the implementation task)
    - All persistence tests use `tmp_path` pytest fixture for real SQLite files in temp directories
    - _Requirements: 1.1, 1.3, 1.4, 1.6, 2.1, 2.3, 2.4, 2.5, 2.6, 3.1, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, 4.1, 4.4, 4.5, 11.1, 11.2, NFR-2, NFR-4, NFR-5_
    - **Files Modified**: `tests/unit/gateway/test_order_ids.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_order_ids.py -v`
    - **Estimated Complexity**: High

  - [x] 1.3 Write concurrent thread test for monotonicity guarantee
    - Add a test in `tests/unit/gateway/test_order_ids.py` that spawns 10 threads, each calling `allocate(count=1)` 1,000 times (10,000 total allocations)
    - Collect all returned IDs from all threads into a single set
    - Assert: set has exactly 10,000 elements (no duplicates), all IDs are strictly increasing (sorted order matches insertion order per thread), no gaps within any individual thread's sequence
    - Verify counter advanced by exactly 10,000
    - Add a second test with mixed `allocate(count=1)` and `allocate(count=3)` from concurrent threads verifying no overlapping ranges
    - _Requirements: 1.1, 1.2, 1.6, 4.2, 11.1, 11.4_
    - **Files Modified**: `tests/unit/gateway/test_order_ids.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_order_ids.py -v -k "concurrent"`
    - **Estimated Complexity**: Medium

  - [x]* 1.4 Write property test: Monotonic Allocation Under Concurrency (Property 1)
    - **Property 1: Monotonic Allocation Under Concurrency** — for any sequence of `allocate(count)` calls from any number of concurrent threads, every returned ID SHALL be strictly greater than all previously returned IDs. No two calls shall ever return overlapping ID ranges, and no ID shall appear in more than one returned tuple, even across 10,000+ concurrent allocations.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 1: Monotonic Allocation Under Concurrency`
    - Use Hypothesis strategies to generate random `count` values (1-10) and random numbers of concurrent threads (2-8)
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 1.1, 1.6, 4.2, 11.1, 11.4**
    - _Requirements: 1.1, 1.6, 4.2, 11.1, 11.4_
    - **Files Modified**: `tests/unit/gateway/test_order_ids_properties.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_order_ids_properties.py -v -k "property_1_"`
    - **Estimated Complexity**: Medium

  - [x]* 1.5 Write property test: Consecutive Block Integrity (Property 2)
    - **Property 2: Consecutive Block Integrity** — for any positive integer `count`, `allocate(count)` SHALL return a tuple of exactly `count` elements where each element equals `first_id + i` for `i` in `[0, count)`. The tuple length always equals `count`, elements are strictly ascending and consecutive, and the internal counter advances by exactly `count`.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 2: Consecutive Block Integrity`
    - Use Hypothesis to generate `count` values in range [1, 100] and sequences of multiple allocations
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 1.3, 4.1, 4.4, 4.5**
    - _Requirements: 1.3, 4.1, 4.4, 4.5_
    - **Files Modified**: `tests/unit/gateway/test_order_ids_properties.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_order_ids_properties.py -v -k "property_2_"`
    - **Estimated Complexity**: Low

  - [x]* 1.6 Write property test: Invalid Input Rejection — Dispenser (Property 3, partial)
    - **Property 3: Invalid Input Rejection (Dispenser)** — for any value `count < 1` passed to `allocate()`, a `ValueError` SHALL be raised without modifying the internal counter. For any value that is not a positive integer passed to `seed()`, a `ValueError` SHALL be raised without modifying the counter.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 3: Invalid Input Rejection (Dispenser)`
    - Use Hypothesis to generate invalid count values (negative ints, zero) and invalid seed values (negative ints, zero, floats, strings)
    - Verify counter unchanged after each rejected call by checking `next_id` property before and after
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 1.4, 2.5**
    - _Requirements: 1.4, 2.5_
    - **Files Modified**: `tests/unit/gateway/test_order_ids_properties.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_order_ids_properties.py -v -k "property_3_"`
    - **Estimated Complexity**: Low

  - [x]* 1.7 Write property test: Seed Monotonicity (Property 4)
    - **Property 4: Seed Monotonicity (Counter Never Decreases)** — for any sequence of `seed(value)` calls with positive integers, the dispenser's `next_id` after each call SHALL be `max(previous_next_id, value)`. The counter SHALL never decrease as a result of seeding. Calling `seed()` multiple times with decreasing values leaves the counter at its highest-ever value.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 4: Seed Monotonicity`
    - Use Hypothesis to generate lists of positive integers as seed sequences, assert counter never decreases after any seed call
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 2.1, 2.3**
    - _Requirements: 2.1, 2.3_
    - **Files Modified**: `tests/unit/gateway/test_order_ids_properties.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_order_ids_properties.py -v -k "property_4_"`
    - **Estimated Complexity**: Low

  - [x]* 1.8 Write property test: Persistence Round-Trip (Property 5)
    - **Property 5: Persistence Round-Trip** — for any sequence of `allocate()` calls on a dispenser backed by a SQLite database, constructing a new `OrderIdDispenser` from the same database path SHALL produce a dispenser whose `next_id` is at least `last_allocated_id + 1` from the previous instance. No ID previously returned by the old instance SHALL ever be returned by the new instance.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 5: Persistence Round-Trip`
    - Use Hypothesis to generate sequences of allocation counts, create dispenser with `tmp_path`, allocate, create new dispenser from same `tmp_path`, verify no overlap
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 2.2, 3.1, 3.4, 4.3**
    - _Requirements: 2.2, 3.1, 3.4, 4.3_
    - **Files Modified**: `tests/unit/gateway/test_order_ids_properties.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_order_ids_properties.py -v -k "property_5_"`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 1 — OrderIdDispenser
  - Ensure all checks pass: `ruff check src/gateway/order_ids.py` (zero violations), `pytest tests/unit/gateway/test_order_ids.py tests/unit/gateway/test_order_ids_properties.py -v` (100% pass rate), and `pytest tests/unit/gateway/test_order_ids.py tests/unit/gateway/test_order_ids_properties.py --cov=src/gateway/order_ids --cov-report=term-missing --cov-fail-under=100` (100% line coverage).

- [x] 3. Layer 2 — AsyncTokenBucketRateLimiter (leaf module, asyncio-only)
  - [x] 3.1 Implement `AsyncTokenBucketRateLimiter` class in `src/gateway/rate_limiter.py`
    - Create `src/gateway/rate_limiter.py` with the full `AsyncTokenBucketRateLimiter` class per the design document
    - Constructor: accept `capacity: int = 50`, `refill_rate: float = 50.0`, `queue_depth_threshold: int = 25`, validate `capacity >= 1` and `refill_rate > 0` (raise `ValueError`), initialize tokens at full `capacity`, set `_last_refill_time` from `time.monotonic()`
    - `acquire(*, priority: int = 0)`: check `_closed` flag (raise `RuntimeError`), call `_refill()`, consume token if available, otherwise create `asyncio.Future`, push `(-priority, sequence, future)` onto `heapq` waiters, monitor queue depth with hysteresis WARNING, `await future` with `CancelledError` cleanup
    - `_refill()`: compute elapsed from `time.monotonic()`, add `elapsed * refill_rate` clamped to `capacity`, call `_wake_waiters()`
    - `_wake_waiters()`: pop highest-priority waiters from heap while tokens available, skip already-done futures (lazy deletion), re-arm warning hysteresis when depth drops to/below threshold
    - `_remove_waiter(future)`: cancel the future so `_wake_waiters` skips it (lazy deletion, no O(n) rebuild)
    - `close()`: set `_closed = True`, cancel all pending futures
    - Read-only properties: `pending_count -> int` (count of non-done waiters), `tokens_available -> float` (refill then return)
    - Module-level `__all__ = ["AsyncTokenBucketRateLimiter"]`
    - Protocol compliance: `acquire()` signature compatible with `RateLimiterProtocol` (`priority` is keyword-only with default)
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 7.1, 7.2, 7.3, 7.4, 8.3, 10.3_
    - **Files Modified**: `src/gateway/rate_limiter.py`
    - **Dependencies**: None (leaf module — uses only stdlib: `asyncio`, `heapq`, `time`, `logging`)
    - **Testing Criteria**: `ruff check src/gateway/rate_limiter.py`
    - **Estimated Complexity**: High

  - [x] 3.2 Write unit tests for `AsyncTokenBucketRateLimiter`
    - Create `tests/unit/gateway/test_rate_limiter.py`
    - Test constructor: `capacity=50, refill_rate=50.0` succeeds with `tokens_available == 50.0`
    - Test constructor: `capacity=0` raises `ValueError`, `capacity=-1` raises `ValueError`
    - Test constructor: `refill_rate=0` raises `ValueError`, `refill_rate=-1.0` raises `ValueError`
    - Test `isinstance(limiter, RateLimiterProtocol)` returns `True` (runtime checkable)
    - Test bare `await limiter.acquire()` (no arguments) succeeds — confirms behavioral protocol compatibility, not just structural
    - Test `acquire()` with full bucket: token consumed immediately, `tokens_available` decreases by 1
    - Test 50 concurrent `acquire()` calls on a capacity-50 limiter: all proceed immediately
    - Test 51st `acquire()` blocks when bucket is exhausted (use `asyncio.wait_for` with short timeout to detect blocking)
    - Test token refill: monkeypatch `time.monotonic` to advance time, verify `tokens_available` increases by `elapsed * refill_rate` clamped to `capacity`
    - Test refill does not exceed capacity: advance time enough to overshoot, verify clamped
    - Test `acquire()` with `priority=5` served before `priority=0` when both waiting
    - Test equal-priority callers served FIFO (arrival order preserved)
    - Test `priority=0` (default) for all callers produces pure FCFS
    - Test negative priority callers served after default-priority callers
    - Test `CancelledError` during wait: waiter removed, no token consumed, remaining waiters unaffected
    - Test `close()` cancels all pending waiters
    - Test `acquire()` after `close()` raises `RuntimeError`
    - Test queue depth WARNING: set `queue_depth_threshold=2`, block 3 callers, verify exactly one WARNING logged
    - Test queue depth hysteresis: after WARNING fires, resolve some waiters to drop below threshold, block again to exceed — verify WARNING fires again (re-armed)
    - Test `pending_count` property accuracy across acquire/resolve/cancel operations
    - Test `tokens_available` property triggers refill and returns value in `[0.0, capacity]`
    - Monkeypatch `time.monotonic` in all timing-dependent tests for deterministic behavior
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 6.1, 6.2, 6.4, 6.5, 6.7, 7.1, 7.2, 7.3, 7.4, NFR-1_
    - **Files Modified**: `tests/unit/gateway/test_rate_limiter.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_rate_limiter.py -v`
    - **Estimated Complexity**: High

  - [x]* 3.3 Write property test: Invalid Input Rejection — Limiter (Property 3, partial)
    - **Property 3: Invalid Input Rejection (Limiter)** — for any `capacity < 1` or `refill_rate <= 0` passed to `AsyncTokenBucketRateLimiter`, a `ValueError` SHALL be raised at construction.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 3: Invalid Input Rejection (Limiter)`
    - Use Hypothesis to generate invalid capacity values (non-positive ints) and invalid refill rates (non-positive floats)
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 5.3**
    - _Requirements: 5.3_
    - **Files Modified**: `tests/unit/gateway/test_rate_limiter_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_rate_limiter_properties.py -v -k "property_3_"`
    - **Estimated Complexity**: Low

  - [x]* 3.4 Write property test: Token Count Invariant (Property 6)
    - **Property 6: Token Count Invariant** — for any sequence of `acquire()` calls and time advances on an `AsyncTokenBucketRateLimiter` with capacity `C`, the `tokens_available` property SHALL always be in the range `[0.0, C]`. Immediately after construction, `tokens_available` SHALL equal `C` (full bucket). The `pending_count` property SHALL always be a non-negative integer.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 6: Token Count Invariant`
    - Use Hypothesis to generate capacity values (1-200), refill rates (0.1-100.0), and sequences of acquire/time-advance operations
    - Monkeypatch `time.monotonic` for deterministic time control
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 5.2, 7.1, 7.4**
    - _Requirements: 5.2, 7.1, 7.4_
    - **Files Modified**: `tests/unit/gateway/test_rate_limiter_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_rate_limiter_properties.py -v -k "property_6_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write property test: Token Consumption and Refill Correctness (Property 7)
    - **Property 7: Token Consumption and Refill Correctness** — for any `AsyncTokenBucketRateLimiter` with capacity `C` and refill_rate `R`, acquiring `N` tokens (where `N <= C`) from a full bucket SHALL reduce `tokens_available` to approximately `C - N`. After a time advance of `T` seconds, the token count SHALL increase by at most `T * R`, clamped to `C`.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 7: Token Consumption and Refill Correctness`
    - Use Hypothesis to generate capacity, refill_rate, N (tokens to consume, 1..capacity), and T (time advance, 0.001..10.0)
    - Monkeypatch `time.monotonic` for deterministic time control
    - Use `math.isclose` with `rel_tol=1e-9` for floating-point comparison
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 5.4, 5.6**
    - _Requirements: 5.4, 5.6_
    - **Files Modified**: `tests/unit/gateway/test_rate_limiter_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_rate_limiter_properties.py -v -k "property_7_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.6 Write property test: Cancellation Safety (Property 8)
    - **Property 8: Cancellation Safety (No Token Leak)** — for any set of pending waiters in the rate limiter, if a subset of them is cancelled via `asyncio.CancelledError`, no token SHALL be consumed for cancelled waiters, the remaining non-cancelled waiters SHALL still receive tokens in priority order when available, and the limiter's internal state SHALL remain consistent.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 8: Cancellation Safety`
    - Use Hypothesis to generate number of waiters (2-20), subset to cancel, and token availability timing
    - Monkeypatch `time.monotonic` for deterministic time control
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 5.7**
    - _Requirements: 5.7_
    - **Files Modified**: `tests/unit/gateway/test_rate_limiter_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_rate_limiter_properties.py -v -k "property_8_"`
    - **Estimated Complexity**: High

  - [x]* 3.7 Write property test: Priority Ordering (Property 9)
    - **Property 9: Priority Ordering** — for any set of callers blocked waiting for tokens with priorities `[p1, p2, ..., pN]`, when tokens become available they SHALL be granted in descending priority order. For any two waiters with equal priority, the one that called `acquire()` first SHALL be served first (FIFO). When all callers use the default priority of 0, the grant order SHALL be pure FCFS.
    - Tag test exactly: `# Feature: order-id-dispenser-rate-limiter, Property 9: Priority Ordering`
    - Use Hypothesis to generate lists of priority values (including duplicates, negatives, and all-zero), create waiters in order, advance time to grant tokens one-by-one, verify grant order matches expected priority-then-FIFO ordering
    - Monkeypatch `time.monotonic` for deterministic time control
    - Minimum 100 examples, `deadline=None`
    - **Validates: Requirements 6.2, 6.5, 6.7**
    - _Requirements: 6.2, 6.5, 6.7_
    - **Files Modified**: `tests/unit/gateway/test_rate_limiter_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_rate_limiter_properties.py -v -k "property_9_"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 2 — AsyncTokenBucketRateLimiter
  - Ensure all checks pass: `ruff check src/gateway/rate_limiter.py` (zero violations), `pytest tests/unit/gateway/test_rate_limiter.py tests/unit/gateway/test_rate_limiter_properties.py -v` (100% pass rate), and `pytest tests/unit/gateway/test_rate_limiter.py tests/unit/gateway/test_rate_limiter_properties.py --cov=src/gateway/rate_limiter --cov-report=term-missing --cov-fail-under=100` (100% line coverage).

- [x] 5. Checkpoint — Both leaf modules complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/gateway/test_order_ids.py tests/unit/gateway/test_order_ids_properties.py tests/unit/gateway/test_rate_limiter.py tests/unit/gateway/test_rate_limiter_properties.py -v`

- [x] 6. Layer 3 — Integration wiring (depends on Layer 1 + Layer 2)
  - [x] 6.1 Extend `LiveContext` with `order_id_dispenser` and `rate_limiter` fields
    - Add two new optional fields AFTER the existing `notifier` field in the `LiveContext` frozen dataclass: `order_id_dispenser: OrderIdDispenser | None = None` and `rate_limiter: RateLimiterProtocol | None = None`
    - Add `TYPE_CHECKING`-guarded imports in the existing `if TYPE_CHECKING:` block: `from src.gateway.order_ids import OrderIdDispenser` and `from src.gateway.gateway import RateLimiterProtocol`
    - Both fields default to `None` — existing call sites constructing `LiveContext` with only `config`, `janus_queue`, and `request_id_dispenser` MUST continue to work without modification
    - Frozen immutability applies to the new fields (any attempt to reassign raises `FrozenInstanceError`)
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5_
    - **Files Modified**: `src/core/context.py`
    - **Dependencies**: Tasks 1.1 and 3.1 must be complete
    - **Testing Criteria**: `ruff check src/core/context.py`
    - **Estimated Complexity**: Low

  - [x] 6.2 Update `src/gateway/__init__.py` with new exports
    - Add imports: `from src.gateway.order_ids import OrderIdDispenser` and `from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter`
    - Add `"AsyncTokenBucketRateLimiter"` and `"OrderIdDispenser"` to the `__all__` list, keeping it alphabetically sorted
    - Verify resulting `__all__` contains: `AsyncTokenBucketRateLimiter`, `ConnectionState`, `IBKRGateway`, `KNOWN_EVENT_TYPES`, `OrderIdDispenser`, `RateLimiterProtocol`
    - _Requirements: 10.1, 10.2, 10.3, 10.4_
    - **Files Modified**: `src/gateway/__init__.py`
    - **Dependencies**: Tasks 1.1 and 3.1 must be complete
    - **Testing Criteria**: `ruff check src/gateway/__init__.py && python -c "from src.gateway import OrderIdDispenser, AsyncTokenBucketRateLimiter; print('OK')"`
    - **Estimated Complexity**: Low

  - [x] 6.3 Modify `live.py` boot sequence to create and wire both components
    - In `_run_gateway()`: after creating `RequestIdDispenser`, create `OrderIdDispenser` with `db_path=Path(config.storage.live_state_db).resolve()` and `start_id=1`
    - Create `AsyncTokenBucketRateLimiter` with `capacity=config.ibkr.outbound_msg_rate_limit` and `refill_rate=float(config.ibkr.outbound_msg_rate_limit)`
    - Pass both to `LiveContext` constructor as named fields `order_id_dispenser=order_id_dispenser` and `rate_limiter=rate_limiter`
    - Pass `rate_limiter` to `IBKRGateway` constructor via existing `rate_limiter` keyword parameter
    - After `async with gateway:` (connection established, `nextValidId` received), seed the dispenser: `if gateway._next_valid_order_id is not None: order_id_dispenser.seed(gateway._next_valid_order_id)`
    - Call `rate_limiter.close()` during shutdown (before `janus_queue.close()`)
    - Add imports for `OrderIdDispenser` and `AsyncTokenBucketRateLimiter`
    - _Requirements: 9.5, 9.6_
    - **Files Modified**: `live.py`
    - **Dependencies**: Tasks 6.1, 6.2 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Medium

  - [x] 6.4 Write unit tests for LiveContext new fields
    - Add tests in `tests/unit/gateway/test_context.py`
    - Test construction with `order_id_dispenser=None` and `rate_limiter=None` (default) — existing tests still pass
    - Test construction with both fields populated (mock `OrderIdDispenser` and mock satisfying `RateLimiterProtocol`)
    - Test `FrozenInstanceError` raised on reassignment of `order_id_dispenser` and `rate_limiter`
    - Test no I/O or side effects from new fields during construction
    - Test existing call sites pattern: `LiveContext(config=..., janus_queue=..., request_id_dispenser=...)` still works without the new fields
    - _Requirements: 9.1, 9.2, 9.3, 9.4_
    - **Files Modified**: `tests/unit/gateway/test_context.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_context.py -v`
    - **Estimated Complexity**: Low

  - [x]* 6.5 Write integration test for boot sequence flow
    - Create `tests/unit/gateway/test_boot_order_ids.py`
    - Test end-to-end: create `OrderIdDispenser` → `seed()` with simulated TWS value → `allocate(count=3)` for bracket → verify 3 consecutive IDs → verify persistence → create `AsyncTokenBucketRateLimiter` → `acquire()` succeeds → `close()` → `acquire()` raises `RuntimeError`
    - Test `LiveContext` construction with both real `OrderIdDispenser` (using `tmp_path`) and real `AsyncTokenBucketRateLimiter` — verify all fields accessible
    - Test the boot sequence order: dispenser created before gateway, seeded after connection, rate limiter closed during shutdown
    - _Requirements: 9.5, 9.6, 11.2_
    - **Files Modified**: `tests/unit/gateway/test_boot_order_ids.py`
    - **Dependencies**: Tasks 6.1, 6.2, 6.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_boot_order_ids.py -v`
    - **Estimated Complexity**: Medium

- [x] 7. Verify Layer 3 — Integration wiring
  - Ensure all checks pass: `ruff check src/core/context.py src/gateway/__init__.py live.py` (zero violations), `pytest tests/unit/gateway/test_context.py tests/unit/gateway/test_boot_order_ids.py -v` (100% pass rate), and `pytest tests/ -x --tb=short` (full suite — zero regressions from LiveContext changes or live.py modifications).

- [x] 8. Final verification gate
  - Run full test suite: `pytest tests/ -x --tb=short` — zero failures
  - Run coverage check on both new modules: `pytest tests/unit/gateway/test_order_ids.py tests/unit/gateway/test_order_ids_properties.py --cov=src/gateway/order_ids --cov-report=term-missing --cov-fail-under=100` and `pytest tests/unit/gateway/test_rate_limiter.py tests/unit/gateway/test_rate_limiter_properties.py --cov=src/gateway/rate_limiter --cov-report=term-missing --cov-fail-under=100`
  - Run linting: `ruff check src/gateway/order_ids.py src/gateway/rate_limiter.py src/core/context.py src/gateway/__init__.py live.py`
  - Verify import-linter: `lint-imports` — zero violations (new gateway modules must not import from `src/backtest/` or `src/execution/`)
  - Verify cross-contamination: `python -c "from src.gateway.order_ids import OrderIdDispenser; from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter; print('Import OK')"` and `python -c "from src.gateway import OrderIdDispenser, AsyncTokenBucketRateLimiter; print('Package export OK')"`
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document (P1–P9)
- Unit tests validate specific examples and edge cases
- All SQLite persistence tests use `tmp_path` fixture — real SQLite in temp directories, no mocks
- Rate limiter timing tests monkeypatch `time.monotonic` for deterministic behavior
- Hypothesis property tests use minimum 100 examples per property, `deadline=None` (CI profile)
- The emergency bypass (Req 8) is a property of the CALLER (gateway/execution layer), not the rate limiter itself — no implementation needed in the limiter. Documented in design and verified by inspection.
- Error code 10147 structural prevention (Req 11) is verified by the monotonic guarantee tests (concurrent 10,000 allocations) and the self-healing seed property test — no separate "error 10147" test needed.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "3.1"] },
    { "id": 1, "tasks": ["1.2", "1.3", "1.4", "1.5", "1.6", "1.7", "1.8", "3.2", "3.3", "3.4", "3.5", "3.6", "3.7"] },
    { "id": 2, "tasks": ["6.1", "6.2"] },
    { "id": 3, "tasks": ["6.3", "6.4"] },
    { "id": 4, "tasks": ["6.5"] }
  ]
}
```
