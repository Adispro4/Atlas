"""Unit tests for src/gateway/rate_limiter.py -- AsyncTokenBucketRateLimiter.

Validates: Requirements 5.1-5.9, 6.1-6.8, 7.1-7.4, NFR-1
from the Feature 4.2 spec.

Timing-dependent tests manipulate the limiter's internal _last_refill_time
and _tokens directly rather than patching time.monotonic (which asyncio also
uses for its event loop scheduling).
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


# ── Helpers ───────────────────────────────────────────────────────────────────


def _run(coro):
    """Run an async coroutine synchronously."""
    return asyncio.run(coro)


def _drain(limiter: AsyncTokenBucketRateLimiter) -> None:
    """Drain all tokens synchronously by manipulating internal state."""
    limiter._tokens = 0.0


def _add_tokens(limiter: AsyncTokenBucketRateLimiter, n: float) -> None:
    """Add tokens by manipulating internal state and wake waiters."""
    import time

    limiter._tokens = min(float(limiter._capacity), limiter._tokens + n)
    limiter._last_refill_time = time.monotonic()
    limiter._wake_waiters()


# ── Constructor Tests ─────────────────────────────────────────────────────────


class TestConstructor:
    """Constructor validation and initial state."""

    def test_default_parameters(self) -> None:
        """Default capacity=50, refill_rate=50.0, tokens start full."""
        limiter = AsyncTokenBucketRateLimiter()
        assert limiter._capacity == 50
        assert limiter._refill_rate == 50.0
        # tokens_available calls _refill which uses real time — just check range
        assert 49.0 <= limiter.tokens_available <= 50.0

    def test_custom_parameters(self) -> None:
        """Custom capacity and refill_rate accepted."""
        limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=5.0)
        assert limiter._capacity == 10
        assert 9.0 <= limiter.tokens_available <= 10.0

    def test_capacity_zero_raises_value_error(self) -> None:
        """Req 5.3: capacity=0 must raise ValueError."""
        with pytest.raises(ValueError, match="capacity must be >= 1, got 0"):
            AsyncTokenBucketRateLimiter(capacity=0)

    def test_capacity_negative_raises_value_error(self) -> None:
        """Req 5.3: capacity=-1 must raise ValueError."""
        with pytest.raises(ValueError, match="capacity must be >= 1, got -1"):
            AsyncTokenBucketRateLimiter(capacity=-1)

    def test_refill_rate_zero_raises_value_error(self) -> None:
        """Req 5.3: refill_rate=0 must raise ValueError."""
        with pytest.raises(ValueError, match="refill_rate must be > 0, got 0"):
            AsyncTokenBucketRateLimiter(refill_rate=0)

    def test_refill_rate_negative_raises_value_error(self) -> None:
        """Req 5.3: refill_rate=-1.0 must raise ValueError."""
        with pytest.raises(ValueError, match="refill_rate must be > 0, got -1.0"):
            AsyncTokenBucketRateLimiter(refill_rate=-1.0)


# ── Protocol Compliance ──────────────────────────────────────────────────────


class TestProtocolCompliance:
    """RateLimiterProtocol structural and behavioral compliance."""

    def test_isinstance_check(self) -> None:
        """Req 5.1: isinstance(limiter, RateLimiterProtocol) == True."""
        from src.gateway.gateway import RateLimiterProtocol

        limiter = AsyncTokenBucketRateLimiter()
        assert isinstance(limiter, RateLimiterProtocol)

    def test_bare_acquire_call(self) -> None:
        """Req 6.3: bare await limiter.acquire() (no args) succeeds."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=5, refill_rate=5.0)
            await limiter.acquire()  # no priority arg

        _run(_test())


# ── Token Consumption Tests ──────────────────────────────────────────────────


class TestTokenConsumption:
    """Token consumption and immediate acquisition."""

    def test_acquire_consumes_one_token(self) -> None:
        """Req 5.4: acquire() with full bucket consumes one token."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=10.0)
            before = limiter._tokens
            await limiter.acquire()
            # Some tiny refill from real time may have occurred, but at least 1 token consumed
            assert limiter._tokens <= before - 0.9

        _run(_test())

    def test_50_concurrent_acquires_on_capacity_50(self) -> None:
        """50 concurrent acquire() calls on capacity-50: all proceed immediately."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=50, refill_rate=50.0)
            tasks = [asyncio.create_task(limiter.acquire()) for _ in range(50)]
            done, pending = await asyncio.wait(tasks, timeout=1.0)
            assert len(done) == 50
            assert len(pending) == 0

        _run(_test())

    def test_acquire_blocks_on_exhausted_bucket(self) -> None:
        """Req 5.5: acquire blocks when bucket exhausted (detected via timeout)."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()  # drain the single token
            _drain(limiter)  # ensure truly zero

            task = asyncio.create_task(limiter.acquire())
            done, pending = await asyncio.wait({task}, timeout=0.05)
            assert len(pending) == 1
            assert len(done) == 0
            assert limiter.pending_count == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        _run(_test())


# ── Refill Tests ─────────────────────────────────────────────────────────────


class TestRefill:
    """Token refill behavior."""

    def test_refill_adds_tokens(self) -> None:
        """Req 5.6: tokens increase after _refill with elapsed time."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=10.0)
            _drain(limiter)
            assert limiter._tokens == 0.0

            # Manually add tokens (simulating time passage)
            _add_tokens(limiter, 5.0)
            assert 4.9 <= limiter._tokens <= 5.1

        _run(_test())

    def test_refill_does_not_exceed_capacity(self) -> None:
        """Req 5.6: refill clamped to capacity."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=10.0)
            _drain(limiter)

            # Add way more than capacity
            _add_tokens(limiter, 100.0)
            assert limiter._tokens == 10.0  # clamped

        _run(_test())

    def test_tokens_available_property_reflects_state(self) -> None:
        """Req 7.4: tokens_available returns value in [0, capacity]."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=10.0)
            await limiter.acquire()
            available = limiter.tokens_available
            assert 0.0 <= available <= 10.0

        _run(_test())


# ── Priority Tests ───────────────────────────────────────────────────────────


class TestPriority:
    """Priority-based ordering when multiple callers wait."""

    def test_higher_priority_served_first(self) -> None:
        """Req 6.2: priority=5 served before priority=0 when both waiting."""

        async def _test() -> None:
            order: list[str] = []
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            async def low_priority() -> None:
                await limiter.acquire(priority=0)
                order.append("low")

            async def high_priority() -> None:
                await limiter.acquire(priority=5)
                order.append("high")

            task_low = asyncio.create_task(low_priority())
            task_high = asyncio.create_task(high_priority())
            await asyncio.sleep(0)  # let tasks enter wait

            # Grant 1 token: should go to high priority
            _add_tokens(limiter, 1.0)
            await asyncio.sleep(0)

            # Grant 1 more token: should go to low priority
            _add_tokens(limiter, 1.0)
            await asyncio.sleep(0)

            await asyncio.gather(task_low, task_high)
            assert order == ["high", "low"]

        _run(_test())

    def test_equal_priority_fifo(self) -> None:
        """Req 6.5: equal-priority callers served in arrival (FIFO) order."""

        async def _test() -> None:
            order: list[int] = []
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            async def waiter(idx: int) -> None:
                await limiter.acquire(priority=0)
                order.append(idx)

            tasks = [asyncio.create_task(waiter(i)) for i in range(3)]
            await asyncio.sleep(0)

            for _ in range(3):
                _add_tokens(limiter, 1.0)
                await asyncio.sleep(0)

            await asyncio.gather(*tasks)
            assert order == [0, 1, 2]

        _run(_test())

    def test_default_priority_gives_fcfs(self) -> None:
        """Req 6.5: all-default priority = pure FCFS."""

        async def _test() -> None:
            order: list[int] = []
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            async def waiter(idx: int) -> None:
                await limiter.acquire()  # bare call, no priority
                order.append(idx)

            tasks = [asyncio.create_task(waiter(i)) for i in range(3)]
            await asyncio.sleep(0)

            for _ in range(3):
                _add_tokens(limiter, 1.0)
                await asyncio.sleep(0)

            await asyncio.gather(*tasks)
            assert order == [0, 1, 2]

        _run(_test())

    def test_negative_priority_served_after_default(self) -> None:
        """Req 6.7: negative priority callers served after default."""

        async def _test() -> None:
            order: list[str] = []
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            async def neg() -> None:
                await limiter.acquire(priority=-5)
                order.append("neg")

            async def default() -> None:
                await limiter.acquire(priority=0)
                order.append("default")

            task_neg = asyncio.create_task(neg())
            task_default = asyncio.create_task(default())
            await asyncio.sleep(0)

            _add_tokens(limiter, 1.0)
            await asyncio.sleep(0)
            _add_tokens(limiter, 1.0)
            await asyncio.sleep(0)

            await asyncio.gather(task_neg, task_default)
            assert order == ["default", "neg"]

        _run(_test())


# ── Cancellation Tests ───────────────────────────────────────────────────────


class TestCancellation:
    """CancelledError handling: no token leak, remaining waiters unaffected."""

    def test_cancelled_waiter_does_not_consume_token(self) -> None:
        """Req 5.7: cancelled waiter removed, no token consumed."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            task = asyncio.create_task(limiter.acquire())
            await asyncio.sleep(0)
            assert limiter.pending_count == 1

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert limiter.pending_count == 0

            # Add 1 token: it should NOT be consumed by the cancelled waiter
            _add_tokens(limiter, 1.0)
            assert limiter._tokens >= 1.0

        _run(_test())

    def test_remaining_waiters_unaffected_by_cancellation(self) -> None:
        """Req 5.7: remaining non-cancelled waiters still receive tokens."""

        async def _test() -> None:
            result: list[str] = []
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            async def keeper() -> None:
                await limiter.acquire()
                result.append("kept")

            task_cancel = asyncio.create_task(limiter.acquire())
            task_keep = asyncio.create_task(keeper())
            await asyncio.sleep(0)

            task_cancel.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_cancel

            _add_tokens(limiter, 1.0)
            await asyncio.sleep(0)
            await task_keep
            assert result == ["kept"]

        _run(_test())


# ── Close Tests ──────────────────────────────────────────────────────────────


class TestClose:
    """close() shutdown behavior."""

    def test_close_cancels_all_pending_waiters(self) -> None:
        """Req 5.9: close() cancels all pending futures."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            tasks = [asyncio.create_task(limiter.acquire()) for _ in range(3)]
            await asyncio.sleep(0)
            assert limiter.pending_count == 3

            limiter.close()

            for task in tasks:
                with pytest.raises(asyncio.CancelledError):
                    await task

        _run(_test())

    def test_acquire_after_close_raises_runtime_error(self) -> None:
        """Req 5.9: acquire() after close() raises RuntimeError."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=5, refill_rate=5.0)
            limiter.close()
            with pytest.raises(RuntimeError, match="Rate limiter is closed"):
                await limiter.acquire()

        _run(_test())


# ── Queue Depth Monitoring Tests ─────────────────────────────────────────────


class TestQueueDepthMonitoring:
    """Queue depth WARNING logging with hysteresis."""

    def test_warning_fires_once_above_threshold(self, caplog: pytest.LogCaptureFixture) -> None:
        """Req 7.2: exactly one WARNING when pending > threshold."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01, queue_depth_threshold=2)
            await limiter.acquire()
            _drain(limiter)

            tasks: list[asyncio.Task[None]] = []
            with caplog.at_level(logging.WARNING):
                for _ in range(5):
                    tasks.append(asyncio.create_task(limiter.acquire()))
                    await asyncio.sleep(0)

            warnings = [r for r in caplog.records if "queue depth" in r.message.lower()]
            assert len(warnings) == 1
            assert "3" in warnings[0].message  # fires at first crossing (3 > threshold 2)
            assert "2" in warnings[0].message  # threshold value

            limiter.close()
            for task in tasks:
                with pytest.raises(asyncio.CancelledError):
                    await task

        _run(_test())

    def test_warning_rearms_after_drop_below_threshold(self, caplog: pytest.LogCaptureFixture) -> None:
        """Req 7.2: WARNING re-arms when pending drops to/below threshold."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01, queue_depth_threshold=1)
            await limiter.acquire()
            _drain(limiter)

            with caplog.at_level(logging.WARNING):
                tasks = [asyncio.create_task(limiter.acquire()) for _ in range(3)]
                await asyncio.sleep(0)

            first_warnings = [r for r in caplog.records if "queue depth" in r.message.lower()]
            assert len(first_warnings) == 1

            # Grant all tokens to drop below threshold
            for _ in range(3):
                _add_tokens(limiter, 1.0)
                await asyncio.sleep(0)
            await asyncio.gather(*tasks)

            # Queue again past threshold: WARNING should fire again
            caplog.clear()
            _drain(limiter)
            with caplog.at_level(logging.WARNING):
                tasks2 = [asyncio.create_task(limiter.acquire()) for _ in range(3)]
                await asyncio.sleep(0)

            second_warnings = [r for r in caplog.records if "queue depth" in r.message.lower()]
            assert len(second_warnings) == 1

            limiter.close()
            for task in tasks2:
                with pytest.raises(asyncio.CancelledError):
                    await task

        _run(_test())

    def test_default_threshold_25_no_warning_at_25(self, caplog: pytest.LogCaptureFixture) -> None:
        """Default queue_depth_threshold=25: 25 waiters do NOT trigger WARNING."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            tasks: list[asyncio.Task[None]] = []
            with caplog.at_level(logging.WARNING):
                for _ in range(25):
                    tasks.append(asyncio.create_task(limiter.acquire()))
                    await asyncio.sleep(0)

            assert limiter.pending_count == 25
            warnings = [r for r in caplog.records if "queue depth" in r.message.lower()]
            assert len(warnings) == 0

            limiter.close()
            for task in tasks:
                with pytest.raises(asyncio.CancelledError):
                    await task

        _run(_test())

    def test_default_threshold_25_warning_at_26(self, caplog: pytest.LogCaptureFixture) -> None:
        """Default queue_depth_threshold=25: 26th waiter triggers exactly one WARNING."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            tasks: list[asyncio.Task[None]] = []
            with caplog.at_level(logging.WARNING):
                for _ in range(26):
                    tasks.append(asyncio.create_task(limiter.acquire()))
                    await asyncio.sleep(0)

            assert limiter.pending_count == 26
            warnings = [r for r in caplog.records if "queue depth" in r.message.lower()]
            assert len(warnings) == 1
            assert "26" in warnings[0].message
            assert "25" in warnings[0].message

            limiter.close()
            for task in tasks:
                with pytest.raises(asyncio.CancelledError):
                    await task

        _run(_test())


# ── Property Accessor Tests ──────────────────────────────────────────────────


class TestProperties:
    """pending_count and tokens_available property accuracy."""

    def test_pending_count_across_operations(self) -> None:
        """Req 7.3: pending_count tracks acquire/resolve/cancel correctly."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            assert limiter.pending_count == 0

            await limiter.acquire()
            _drain(limiter)

            task1 = asyncio.create_task(limiter.acquire())
            task2 = asyncio.create_task(limiter.acquire())
            await asyncio.sleep(0)
            assert limiter.pending_count == 2

            # Cancel one
            task1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task1
            assert limiter.pending_count == 1

            # Resolve the other
            _add_tokens(limiter, 1.0)
            await asyncio.sleep(0)
            await task2
            assert limiter.pending_count == 0

        _run(_test())

    def test_tokens_available_in_valid_range(self) -> None:
        """Req 7.4: tokens_available always in [0.0, capacity]."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=10.0)
            available = limiter.tokens_available
            assert 0.0 <= available <= 10.0

            await limiter.acquire()
            available = limiter.tokens_available
            assert 0.0 <= available <= 10.0

        _run(_test())

    def test_tokens_available_never_negative(self) -> None:
        """Req 7.4: tokens_available is always >= 0."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=3, refill_rate=3.0)
            for _ in range(3):
                await limiter.acquire()
            _drain(limiter)
            assert limiter.tokens_available >= 0.0

        _run(_test())


# ── Coverage Gap Tests ────────────────────────────────────────────────────────


class TestCoverageGaps:
    """Tests targeting specific uncovered code paths for 100% coverage."""

    def test_refill_via_real_time_monotonic(self) -> None:
        """Exercise _refill() with real time.monotonic() elapsed > 0.

        Covers lines 141-145 (the token computation inside _refill).
        """

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=100, refill_rate=10000.0)
            # Drain all tokens
            for _ in range(100):
                await limiter.acquire()
            # Now call tokens_available which triggers _refill() with real time.
            # With refill_rate=10000, even a microsecond gives tokens.
            available = limiter.tokens_available
            # The real-time refill path (elapsed > 0) was exercised.
            assert available >= 0.0

        _run(_test())

    def test_remove_waiter_cancels_not_done_future(self) -> None:
        """Exercise _remove_waiter on a future that is NOT yet done.

        Covers line 173 (future.cancel() inside _remove_waiter).
        """

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=1, refill_rate=0.01)
            await limiter.acquire()
            _drain(limiter)

            # Create a future manually and push it into the waiter heap
            loop = asyncio.get_running_loop()
            future: asyncio.Future[None] = loop.create_future()
            assert not future.done()

            # Call _remove_waiter directly with a not-done future
            limiter._remove_waiter(future)
            assert future.cancelled()

        _run(_test())
