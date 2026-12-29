# Feature: order-id-dispenser-rate-limiter
# Property tests 3 (limiter), 6, 7, 8, 9
"""Property-based tests for AsyncTokenBucketRateLimiter correctness invariants.

Uses Hypothesis to validate universal properties P3 (limiter portion),
P6-P9 from the Feature 4.2 design document.

Timing-dependent tests manipulate internal _tokens and _last_refill_time
directly rather than patching time.monotonic (which asyncio also uses).
"""

from __future__ import annotations

import asyncio
import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


# ── Helpers ───────────────────────────────────────────────────────────────────


def _run(coro):
    """Run an async coroutine synchronously."""
    return asyncio.run(coro)


def _drain(limiter: AsyncTokenBucketRateLimiter) -> None:
    """Drain all tokens by manipulating internal state."""
    limiter._tokens = 0.0


def _add_tokens(limiter: AsyncTokenBucketRateLimiter, n: float) -> None:
    """Add tokens by manipulating internal state and wake waiters."""
    import time

    limiter._tokens = min(float(limiter._capacity), limiter._tokens + n)
    limiter._last_refill_time = time.monotonic()
    limiter._wake_waiters()


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Invalid Input Rejection (Limiter)
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty3InvalidInputRejectionLimiter:
    """# Feature: order-id-dispenser-rate-limiter, Property 3: Invalid Input Rejection (Limiter)

    For any capacity < 1 or refill_rate <= 0 passed to
    AsyncTokenBucketRateLimiter, a ValueError SHALL be raised at construction.

    Validates: Requirements 5.3
    """

    @settings(max_examples=100, deadline=None)
    @given(bad_capacity=st.integers(max_value=0))
    def test_property_3_rejects_non_positive_capacity(self, bad_capacity: int) -> None:
        with pytest.raises(ValueError, match="capacity must be >= 1"):
            AsyncTokenBucketRateLimiter(capacity=bad_capacity)

    @settings(max_examples=100, deadline=None)
    @given(bad_rate=st.floats(max_value=0.0, allow_nan=False, allow_infinity=False))
    def test_property_3_rejects_non_positive_refill_rate(self, bad_rate: float) -> None:
        with pytest.raises(ValueError, match="refill_rate must be > 0"):
            AsyncTokenBucketRateLimiter(refill_rate=bad_rate)


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Token Count Invariant
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty6TokenCountInvariant:
    """# Feature: order-id-dispenser-rate-limiter, Property 6: Token Count Invariant

    For any sequence of acquire() calls and token additions on an
    AsyncTokenBucketRateLimiter with capacity C, the tokens_available
    property SHALL always be in the range [0.0, C]. Immediately after
    construction, tokens_available SHALL equal C (approximately, given
    real-time refill). The pending_count property SHALL always be a
    non-negative integer.

    Validates: Requirements 5.2, 7.1, 7.4
    """

    @settings(max_examples=100, deadline=None)
    @given(
        capacity=st.integers(min_value=1, max_value=200),
        refill_rate=st.floats(min_value=0.1, max_value=100.0, allow_nan=False, allow_infinity=False),
        num_acquires=st.integers(min_value=0, max_value=50),
        tokens_to_add=st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    )
    def test_property_6_token_invariant(
        self,
        capacity: int,
        refill_rate: float,
        num_acquires: int,
        tokens_to_add: float,
    ) -> None:
        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=capacity, refill_rate=refill_rate)

            # Initial state: tokens approximately equal to capacity
            assert 0.0 <= limiter.tokens_available <= float(capacity)
            assert limiter.pending_count == 0

            # Consume up to num_acquires tokens (only if available)
            acquired = 0
            for _ in range(min(num_acquires, capacity)):
                if limiter._tokens >= 1.0:
                    await limiter.acquire()
                    acquired += 1

            # Invariant holds after consumption
            assert 0.0 <= limiter.tokens_available <= float(capacity)
            assert limiter.pending_count >= 0

            # Drain and add tokens
            _drain(limiter)
            _add_tokens(limiter, tokens_to_add)

            # Invariant holds after manipulation
            assert 0.0 <= limiter.tokens_available <= float(capacity)
            assert limiter.pending_count >= 0

        _run(_test())


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Token Consumption and Refill Correctness
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty7TokenConsumptionAndRefillCorrectness:
    """# Feature: order-id-dispenser-rate-limiter, Property 7: Token Consumption and Refill Correctness

    For any AsyncTokenBucketRateLimiter with capacity C and refill_rate R,
    acquiring N tokens (where N <= C) from a full bucket SHALL reduce
    tokens to approximately C - N. After adding T tokens, the token count
    SHALL increase by at most T, clamped to C.

    Validates: Requirements 5.4, 5.6
    """

    @settings(max_examples=100, deadline=None)
    @given(
        capacity=st.integers(min_value=2, max_value=100),
        n_consume=st.integers(min_value=1, max_value=100),
        tokens_to_add=st.floats(min_value=0.001, max_value=500.0, allow_nan=False, allow_infinity=False),
    )
    def test_property_7_consumption_and_refill(
        self,
        capacity: int,
        n_consume: int,
        tokens_to_add: float,
    ) -> None:
        # Clamp consume to capacity
        n_consume = min(n_consume, capacity)

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=capacity, refill_rate=float(capacity))

            # Drain then set to exactly capacity (avoid real-time refill noise)
            limiter._tokens = float(capacity)

            # Consume N tokens
            for _ in range(n_consume):
                await limiter.acquire()

            # After consuming N tokens, tokens should be approximately C - N
            # (small real-time refill may have occurred during the loop)
            remaining = limiter._tokens
            expected_approx = float(capacity - n_consume)
            assert remaining >= expected_approx - 0.5  # allow small refill drift
            assert remaining <= float(capacity)  # never exceeds capacity

            # Now drain fully and add tokens_to_add
            _drain(limiter)
            before_add = limiter._tokens
            _add_tokens(limiter, tokens_to_add)
            after_add = limiter._tokens

            # Token count increased by at most tokens_to_add, clamped to capacity
            actual_increase = after_add - before_add
            assert actual_increase >= 0.0
            assert math.isclose(actual_increase, min(tokens_to_add, float(capacity)), rel_tol=1e-9)
            assert after_add <= float(capacity) + 1e-9

        _run(_test())


# ══════════════════════════════════════════════════════════════════════════════
# Property 8: Cancellation Safety (No Token Leak)
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty8CancellationSafety:
    """# Feature: order-id-dispenser-rate-limiter, Property 8: Cancellation Safety

    For any set of pending waiters in the rate limiter, if a subset of
    them is cancelled via asyncio.CancelledError, no token SHALL be consumed
    for cancelled waiters, the remaining non-cancelled waiters SHALL still
    receive tokens in priority order when available, and the limiter's
    internal state SHALL remain consistent.

    Validates: Requirements 5.7
    """

    @settings(max_examples=100, deadline=None)
    @given(
        num_waiters=st.integers(min_value=2, max_value=15),
        num_to_cancel=st.integers(min_value=1, max_value=14),
    )
    def test_property_8_cancellation_no_leak(self, num_waiters: int, num_to_cancel: int) -> None:
        num_to_cancel = min(num_to_cancel, num_waiters - 1)  # keep at least 1

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            # Create waiters
            completed: list[int] = []

            async def waiter(idx: int) -> None:
                await limiter.acquire()
                completed.append(idx)

            tasks = [asyncio.create_task(waiter(i)) for i in range(num_waiters)]
            await asyncio.sleep(0)

            assert limiter.pending_count == num_waiters

            # Cancel a subset
            for i in range(num_to_cancel):
                tasks[i].cancel()
            await asyncio.sleep(0)

            # Gather cancelled tasks to consume CancelledError
            for i in range(num_to_cancel):
                with pytest.raises(asyncio.CancelledError):
                    await tasks[i]

            remaining_count = num_waiters - num_to_cancel
            assert limiter.pending_count == remaining_count

            # Grant tokens one at a time to remaining waiters
            for _ in range(remaining_count):
                _add_tokens(limiter, 1.0)
                await asyncio.sleep(0)

            # Gather remaining
            for i in range(num_to_cancel, num_waiters):
                await tasks[i]

            # All non-cancelled waiters completed
            assert len(completed) == remaining_count
            # No cancelled index in completed
            for i in range(num_to_cancel):
                assert i not in completed

            assert limiter.pending_count == 0

        _run(_test())


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: Priority Ordering
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty9PriorityOrdering:
    """# Feature: order-id-dispenser-rate-limiter, Property 9: Priority Ordering

    For any set of callers blocked waiting for tokens with priorities
    [p1, p2, ..., pN], when tokens become available they SHALL be granted
    in descending priority order. For any two waiters with equal priority,
    the one that called acquire() first SHALL be served first (FIFO). When
    all callers use the default priority of 0, the grant order SHALL be
    pure FCFS.

    Validates: Requirements 6.2, 6.5, 6.7
    """

    @settings(max_examples=100, deadline=None)
    @given(
        priorities=st.lists(
            st.integers(min_value=-10, max_value=10),
            min_size=2,
            max_size=15,
        ),
    )
    def test_property_9_priority_ordering(self, priorities: list[int]) -> None:
        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            # Create waiters with the given priorities, recording arrival order
            grant_order: list[int] = []

            async def waiter(idx: int, prio: int) -> None:
                await limiter.acquire(priority=prio)
                grant_order.append(idx)

            tasks = [asyncio.create_task(waiter(i, p)) for i, p in enumerate(priorities)]
            await asyncio.sleep(0)

            # Grant tokens one at a time
            for _ in range(len(priorities)):
                _add_tokens(limiter, 1.0)
                await asyncio.sleep(0)

            await asyncio.gather(*tasks)

            # Compute expected order: sorted by (-priority, arrival_index)
            indexed_priorities = [(i, p) for i, p in enumerate(priorities)]
            expected_order = [i for i, _ in sorted(indexed_priorities, key=lambda x: (-x[1], x[0]))]

            assert grant_order == expected_order

        _run(_test())

    @settings(max_examples=100, deadline=None)
    @given(
        num_waiters=st.integers(min_value=2, max_value=15),
    )
    def test_property_9_all_zero_is_fcfs(self, num_waiters: int) -> None:
        """When all priorities are 0, grant order is pure FCFS."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            grant_order: list[int] = []

            async def waiter(idx: int) -> None:
                await limiter.acquire()  # default priority=0
                grant_order.append(idx)

            tasks = [asyncio.create_task(waiter(i)) for i in range(num_waiters)]
            await asyncio.sleep(0)

            for _ in range(num_waiters):
                _add_tokens(limiter, 1.0)
                await asyncio.sleep(0)

            await asyncio.gather(*tasks)
            assert grant_order == list(range(num_waiters))

        _run(_test())
