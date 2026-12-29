"""Integration tests for Feature 4.2 boot sequence flow.

End-to-end: OrderIdDispenser -> seed -> allocate bracket -> verify persistence
-> AsyncTokenBucketRateLimiter -> acquire -> close -> RuntimeError.
Also verifies LiveContext construction with both real components.

Validates: Requirements 9.5, 9.6, 11.2
"""

from __future__ import annotations

import asyncio
from pathlib import Path  # noqa: TC003 -- used at runtime: tmp_path / "..."
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


# ── Helpers ───────────────────────────────────────────────────────────────────


def _run(coro):
    """Run an async coroutine synchronously."""
    return asyncio.run(coro)


# ── End-to-End Boot Sequence ─────────────────────────────────────────────────


class TestBootSequenceFlow:
    """End-to-end integration of both Feature 4.2 components."""

    def test_dispenser_seed_allocate_bracket_persist_reload(self, tmp_path: Path) -> None:
        """Full dispenser lifecycle: create -> seed -> allocate bracket -> persist -> reload."""
        db_path = tmp_path / "boot_state.sqlite"

        # Step 1: Create dispenser (simulates boot)
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d1.next_id == 1
        assert d1.last_allocated_id is None

        # Step 2: Seed from TWS nextValidId (simulates connection handshake)
        d1.seed(100)
        assert d1.next_id == 100

        # Step 3: Allocate bracket (parent + TP + SL)
        bracket_ids = d1.allocate(count=3)
        assert bracket_ids == (100, 101, 102)
        assert d1.last_allocated_id == 102

        # Step 4: Verify persistence
        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d2.next_id == 103  # persisted(102) + 1
        assert d2.last_allocated_id == 102

        # Step 5: New allocations continue from persisted state
        single_id = d2.allocate(count=1)
        assert single_id == (103,)

    def test_rate_limiter_acquire_close_error(self) -> None:
        """Full limiter lifecycle: create -> acquire -> close -> RuntimeError."""

        async def _test() -> None:
            limiter = AsyncTokenBucketRateLimiter(capacity=5, refill_rate=5.0)

            # Step 1: Acquire succeeds on fresh limiter
            await limiter.acquire()
            assert limiter._tokens < 5.0

            # Step 2: Close the limiter
            limiter.close()

            # Step 3: Acquire after close raises RuntimeError
            with pytest.raises(RuntimeError, match="Rate limiter is closed"):
                await limiter.acquire()

        _run(_test())

    def test_live_context_with_both_real_components(self, tmp_path: Path) -> None:
        """LiveContext construction with real OrderIdDispenser and real AsyncTokenBucketRateLimiter."""
        db_path = tmp_path / "ctx_state.sqlite"
        dispenser = OrderIdDispenser(db_path=db_path, start_id=1)
        limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=10.0)

        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=RequestIdDispenser(start_id=1000),
            order_id_dispenser=dispenser,
            rate_limiter=limiter,
        )

        # All fields accessible
        assert ctx.order_id_dispenser is dispenser
        assert ctx.rate_limiter is limiter

        # Components functional through context
        ids = ctx.order_id_dispenser.allocate(count=3)
        assert len(ids) == 3
        assert ids == (1, 2, 3)

    def test_boot_sequence_order(self, tmp_path: Path) -> None:
        """Verify the boot sequence: dispenser created before gateway seed, limiter closed on shutdown."""
        db_path = tmp_path / "order_state.sqlite"

        # 1. Create dispenser (before gateway)
        dispenser = OrderIdDispenser(db_path=db_path, start_id=1)

        # 2. Create rate limiter
        limiter = AsyncTokenBucketRateLimiter(capacity=50, refill_rate=50.0)

        # 3. Seed from simulated TWS nextValidId (after connection)
        dispenser.seed(500)
        assert dispenser.next_id == 500

        # 4. Normal operations
        ids = dispenser.allocate(count=3)
        assert ids == (500, 501, 502)

        # 5. Shutdown: close limiter
        limiter.close()
        assert limiter._closed is True

        # 6. Verify limiter rejects after close
        async def _test_closed() -> None:
            with pytest.raises(RuntimeError, match="Rate limiter is closed"):
                await limiter.acquire()

        _run(_test_closed())

    def test_dual_process_isolation(self, tmp_path: Path) -> None:
        """Verify separate DB paths produce independent dispensers (architecture.md S1)."""
        live_db = tmp_path / "live_state.sqlite"
        paper_db = tmp_path / "paper_state.sqlite"

        live_dispenser = OrderIdDispenser(db_path=live_db, start_id=1)
        paper_dispenser = OrderIdDispenser(db_path=paper_db, start_id=1)

        # Both start at 1 independently
        live_ids = live_dispenser.allocate(count=5)
        paper_ids = paper_dispenser.allocate(count=5)

        # Same ID ranges (independent counters)
        assert live_ids == paper_ids == (1, 2, 3, 4, 5)

        # Seed one, other unaffected
        live_dispenser.seed(1000)
        assert live_dispenser.next_id == 1000
        assert paper_dispenser.next_id == 6  # unchanged
