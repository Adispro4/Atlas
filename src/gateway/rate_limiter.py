"""Async token-bucket rate limiter with priority support.

Enforces the IBKR 50 msg/sec outbound message cap. Implements
RateLimiterProtocol from src/gateway/gateway.py.

Dependency constraints (architecture.md §4):
  - src/gateway/ MUST NOT import from src/backtest/ or src/execution/.
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import time


__all__: list[str] = ["AsyncTokenBucketRateLimiter"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}


class AsyncTokenBucketRateLimiter:
    """Async token-bucket rate limiter with priority-based queuing.

    Satisfies ``RateLimiterProtocol`` (``isinstance`` check passes at
    runtime). When the bucket is empty, callers ``await acquire()``
    until a token becomes available — never rejected (Risk Gate #10).

    Priority queuing: higher ``priority`` values are served first.
    Ties broken by arrival order (FIFO). Default priority 0 gives
    pure FCFS when no caller specifies priority.

    Internal heap structure: ``(-priority, sequence_counter, asyncio.Future)``.
    Negation converts min-heap to max-priority-first.

    Parameters
    ----------
    capacity
        Maximum tokens (burst size). Must be >= 1.
    refill_rate
        Tokens per second. Must be > 0.
    queue_depth_threshold
        Pending waiter count above which a WARNING is logged (once,
        re-armed when count drops back to or below threshold).

    Raises
    ------
    ValueError
        If ``capacity < 1`` or ``refill_rate <= 0``.
    """

    def __init__(
        self,
        capacity: int = 50,
        refill_rate: float = 50.0,
        queue_depth_threshold: int = 25,
    ) -> None:
        if capacity < 1:
            msg = f"capacity must be >= 1, got {capacity}"
            raise ValueError(msg)
        if refill_rate <= 0:
            msg = f"refill_rate must be > 0, got {refill_rate}"
            raise ValueError(msg)

        self._capacity: int = capacity
        self._refill_rate: float = refill_rate
        self._tokens: float = float(capacity)  # start full
        self._last_refill_time: float = time.monotonic()

        # Priority wait queue: (-priority, sequence, Future)
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._sequence: int = 0

        # Queue depth monitoring with hysteresis
        self._queue_depth_threshold: int = queue_depth_threshold
        self._warning_armed: bool = True  # eligible to fire warning

        # Shutdown
        self._closed: bool = False

    async def acquire(self, *, priority: int = 0) -> None:
        """Acquire one token. Blocks if bucket is empty.

        Compatible with ``RateLimiterProtocol`` (``priority`` is
        keyword-only with default, so bare ``acquire()`` works).

        Parameters
        ----------
        priority
            Higher values served first when multiple callers wait.
            Default 0 = no priority advantage. Negative = lower than
            default. Unbounded range.

        Raises
        ------
        RuntimeError
            If the limiter has been closed via ``close()``.
        asyncio.CancelledError
            Propagated if the caller's task is cancelled while waiting.
        """
        if self._closed:
            msg = "Rate limiter is closed"
            raise RuntimeError(msg)

        self._refill()

        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return

        # Must wait for a token
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (-priority, self._sequence, future)
        self._sequence += 1
        heapq.heappush(self._waiters, entry)

        # Queue depth monitoring with hysteresis
        pending = self.pending_count
        if pending > self._queue_depth_threshold and self._warning_armed:
            logger.warning(
                "Rate limiter queue depth %d exceeds threshold %d",
                pending,
                self._queue_depth_threshold,
                extra=_DOMAIN,
            )
            self._warning_armed = False

        try:
            await future
        except asyncio.CancelledError:
            # Remove cancelled waiter without consuming a token
            self._remove_waiter(future)
            raise

    def _refill(self) -> None:
        """Lazy token refill based on elapsed monotonic time."""
        now = time.monotonic()
        elapsed = now - self._last_refill_time
        if elapsed > 0:
            self._tokens = min(
                float(self._capacity),
                self._tokens + elapsed * self._refill_rate,
            )
            self._last_refill_time = now

        # Wake waiters if tokens available
        self._wake_waiters()

    def _wake_waiters(self) -> None:
        """Grant tokens to highest-priority pending waiters."""
        while self._waiters and self._tokens >= 1.0:
            neg_prio, seq, future = heapq.heappop(self._waiters)
            if future.done():
                # Already cancelled — skip without consuming a token
                continue
            self._tokens -= 1.0
            future.set_result(None)

        # Re-arm warning hysteresis when depth drops to/below threshold
        if self.pending_count <= self._queue_depth_threshold:
            self._warning_armed = True

    def _remove_waiter(self, future: asyncio.Future[None]) -> None:
        """Remove a specific waiter from the heap (cancellation path).

        Marks the future as cancelled so _wake_waiters skips it.
        The entry remains in the heap (lazy deletion) to avoid O(n)
        heap rebuild. _wake_waiters already skips done() futures.
        """
        if not future.done():
            future.cancel()

    def close(self) -> None:
        """Shut down the limiter. Subsequent acquire() raises RuntimeError.

        Cancels all pending waiters.
        """
        self._closed = True
        while self._waiters:
            neg_prio, seq, future = heapq.heappop(self._waiters)
            if not future.done():
                future.cancel()

    @property
    def pending_count(self) -> int:
        """Number of callers currently waiting for tokens (non-negative).

        O(n) scan over the heap, skipping done/cancelled futures (lazy
        deletion). With <= 50 waiters at max throughput, this is sub-microsecond.
        A separate counter was considered but adds correctness complexity
        with lazy heap deletion that outweighs the performance gain at
        this scale.
        """
        return sum(1 for _, _, f in self._waiters if not f.done())

    @property
    def tokens_available(self) -> float:
        """Current token count in [0.0, capacity].

        Triggers a refill computation which may also wake pending waiters
        if tokens have accumulated since the last check. This is intentional --
        a diagnostic read should not leave stale waiters blocked when tokens
        are available.
        """
        self._refill()
        return self._tokens
