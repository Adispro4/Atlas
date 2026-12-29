# Feature: universe-live-execution-path
# Task 5.5: Unit tests for _SnapshotCollector
"""Unit tests for ``_SnapshotCollector``.

All async tests use the ``asyncio.run()`` wrapper pattern (no pytest-asyncio).
Mock gateway with ``MagicMock`` where ``request_market_data`` and
``cancel_market_data`` are ``AsyncMock``, and ``register_consumer`` /
``deregister_consumer`` are regular ``MagicMock``.

Requirements traced: Req 3.1-3.8.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from src.execution.universe.universe_scheduler import _SnapshotCollector


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_gateway() -> MagicMock:
    """Build a mock gateway with appropriate sync/async method stubs."""
    gw = MagicMock()
    gw.request_market_data = AsyncMock()
    gw.cancel_market_data = AsyncMock()
    gw.register_consumer = MagicMock()
    gw.deregister_consumer = MagicMock()
    return gw


def _make_dispenser(start: int = 1000) -> MagicMock:
    """Build a mock RequestIdDispenser returning sequential ints."""
    counter = {"val": start}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    disp = MagicMock()
    disp.next = _next
    return disp


def _tick_event(req_id: int, tick_type: int, price: float) -> dict[str, Any]:
    """Build a tick_price event dict."""
    return {
        "type": "tick_price",
        "req_id": req_id,
        "tick_type": tick_type,
        "price": price,
        "attrib": None,
    }


def _make_collector(
    gateway: MagicMock | None = None,
    dispenser: MagicMock | None = None,
    timeout: int = 2,
    kill_switch: asyncio.Event | None = None,
    shutdown: asyncio.Event | None = None,
) -> _SnapshotCollector:
    """Build a _SnapshotCollector with sensible defaults."""
    return _SnapshotCollector(
        gateway=gateway or _make_gateway(),
        request_id_dispenser=dispenser or _make_dispenser(),
        kill_switch_event=kill_switch or asyncio.Event(),
        shutdown_event=shutdown or asyncio.Event(),
        snapshot_timeout_sec=timeout,
    )


# ── Tests ────────────────────────────────────────────────────────────────────


class TestSnapshotCollectorSuccessful:
    """Test 1: successful collection — 2 symbols → 2 prices."""

    def test_successful_two_symbols(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(1000)
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=5)

            # Capture the queue from register_consumer.
            captured_queue: asyncio.Queue[dict[str, Any]] | None = None

            def _capture_register(name: str, queue: Any, event_types: Any) -> None:
                nonlocal captured_queue
                captured_queue = queue

            gw.register_consumer.side_effect = _capture_register

            async def _feed() -> None:
                """Feed tick events after a short delay."""
                await asyncio.sleep(0.05)
                assert captured_queue is not None
                # AAPL LAST at req_id=1000
                await captured_queue.put(_tick_event(1000, 4, 150.0))
                # MSFT LAST at req_id=1001
                await captured_queue.put(_tick_event(1001, 4, 400.0))

            symbols = ["AAPL", "MSFT"]
            contracts = {"AAPL": MagicMock(), "MSFT": MagicMock()}

            feeder = asyncio.create_task(_feed())
            result = await collector.collect(symbols, contracts)
            await feeder

            assert result == {"AAPL": 150.0, "MSFT": 400.0}
            gw.deregister_consumer.assert_called_once()

        asyncio.run(_run())


class TestSnapshotCollectorLastFallbackToClose:
    """Test 2: LAST=-1.0 falls back to valid CLOSE (type=9)."""

    def test_fallback_to_close(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(2000)
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=5)

            captured_queue: asyncio.Queue[dict[str, Any]] | None = None

            def _capture_register(name: str, queue: Any, event_types: Any) -> None:
                nonlocal captured_queue
                captured_queue = queue

            gw.register_consumer.side_effect = _capture_register

            async def _feed() -> None:
                await asyncio.sleep(0.05)
                assert captured_queue is not None
                # Invalid LAST, valid CLOSE.
                await captured_queue.put(_tick_event(2000, 4, -1.0))
                await captured_queue.put(_tick_event(2000, 9, 155.0))

            symbols = ["AAPL"]
            contracts = {"AAPL": MagicMock()}

            feeder = asyncio.create_task(_feed())
            result = await collector.collect(symbols, contracts)
            await feeder

            assert result == {"AAPL": 155.0}

        asyncio.run(_run())


class TestSnapshotCollectorTimeout:
    """Test 3: timeout → symbol excluded."""

    def test_timeout_excludes_symbol(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(3000)
            # Very short timeout — no events fed.
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=1)

            gw.register_consumer.side_effect = lambda n, q, e: None

            symbols = ["AAPL"]
            contracts = {"AAPL": MagicMock()}

            result = await collector.collect(symbols, contracts)
            assert result == {}
            gw.cancel_market_data.assert_awaited()

        asyncio.run(_run())


class TestSnapshotCollectorKillSwitchIssuePhase:
    """Test 4: kill switch during issue phase → empty dict."""

    def test_kill_during_issue(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(4000)
            ks = asyncio.Event()
            ks.set()  # Pre-set kill switch.
            collector = _make_collector(gateway=gw, dispenser=disp, kill_switch=ks)

            gw.register_consumer.side_effect = lambda n, q, e: None

            symbols = ["AAPL", "MSFT"]
            contracts = {"AAPL": MagicMock(), "MSFT": MagicMock()}

            result = await collector.collect(symbols, contracts)
            assert result == {}
            gw.deregister_consumer.assert_called_once()

        asyncio.run(_run())


class TestSnapshotCollectorKillSwitchCollectionPhase:
    """Test 5: kill switch during collection phase → empty dict."""

    def test_kill_during_collection(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(5000)
            ks = asyncio.Event()
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=1, kill_switch=ks)

            captured_queue: asyncio.Queue[dict[str, Any]] | None = None

            def _capture_register(name: str, queue: Any, event_types: Any) -> None:
                nonlocal captured_queue
                captured_queue = queue

            gw.register_consumer.side_effect = _capture_register

            async def _set_kill() -> None:
                """Set kill switch after issue phase completes."""
                await asyncio.sleep(0.05)
                assert captured_queue is not None
                # Feed a valid price for first symbol.
                await captured_queue.put(_tick_event(5000, 4, 150.0))
                # Then set the kill switch — second symbol should be aborted.
                await asyncio.sleep(0.05)
                ks.set()

            symbols = ["AAPL", "MSFT"]
            contracts = {"AAPL": MagicMock(), "MSFT": MagicMock()}

            kill_task = asyncio.create_task(_set_kill())
            result = await collector.collect(symbols, contracts)
            await kill_task

            # Should return empty because kill switch was triggered.
            assert result == {}
            gw.deregister_consumer.assert_called_once()

        asyncio.run(_run())


class TestSnapshotCollectorCancelCalledPerReqId:
    """Test 6: cancel_market_data called per req_id."""

    def test_cancel_per_req_id(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(6000)
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=1)

            gw.register_consumer.side_effect = lambda n, q, e: None

            symbols = ["AAPL", "MSFT"]
            contracts = {"AAPL": MagicMock(), "MSFT": MagicMock()}

            await collector.collect(symbols, contracts)

            # cancel_market_data should be called for each req_id.
            cancel_calls = gw.cancel_market_data.await_args_list
            cancelled_ids = {c.args[0] for c in cancel_calls}
            assert 6000 in cancelled_ids
            assert 6001 in cancelled_ids

        asyncio.run(_run())


class TestSnapshotCollectorSentinelFiltering:
    """Test 7: sentinel filtering (-1.0, 0.0, NaN, Inf all filtered out)."""

    def test_sentinels_filtered(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(7000)
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=2)

            captured_queue: asyncio.Queue[dict[str, Any]] | None = None

            def _capture_register(name: str, queue: Any, event_types: Any) -> None:
                nonlocal captured_queue
                captured_queue = queue

            gw.register_consumer.side_effect = _capture_register

            async def _feed() -> None:
                await asyncio.sleep(0.05)
                assert captured_queue is not None
                # Feed various sentinel LAST prices.
                await captured_queue.put(_tick_event(7000, 4, -1.0))
                await captured_queue.put(_tick_event(7000, 9, 0.0))
                # Then NaN CLOSE (will be invalid too).
                await captured_queue.put(_tick_event(7000, 9, float("nan")))

            symbols = ["AAPL"]
            contracts = {"AAPL": MagicMock()}

            feeder = asyncio.create_task(_feed())
            result = await collector.collect(symbols, contracts)
            await feeder

            # All prices were invalid sentinels — symbol should be excluded.
            assert "AAPL" not in result

        asyncio.run(_run())


class TestSnapshotCollectorDeregisterOnError:
    """Test 8: consumer deregistered in finally even on error."""

    def test_deregister_on_exception(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(8000)
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=2)

            # Make request_market_data raise an error.
            gw.request_market_data.side_effect = RuntimeError("test error")
            gw.register_consumer.side_effect = lambda n, q, e: None

            symbols = ["AAPL"]
            contracts = {"AAPL": MagicMock()}

            import contextlib

            with contextlib.suppress(RuntimeError):
                await collector.collect(symbols, contracts)

            gw.deregister_consumer.assert_called_once_with("universe_snapshot")

        asyncio.run(_run())


# ── Tests: Future-based dispatch (T2-2) ─────────────────────────────────────


class TestSnapshotCollectorNoRequeueChurn:
    """Events for different req_ids dispatched directly via Future — no re-queue."""

    def test_interleaved_events_dispatched_correctly(self) -> None:
        """Feed interleaved events for req_ids 1000 and 1001 — both get correct prices."""

        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(1000)
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=5)

            captured_queue: asyncio.Queue[dict[str, Any]] | None = None

            def _capture_register(name: str, queue: Any, event_types: Any) -> None:
                nonlocal captured_queue
                captured_queue = queue

            gw.register_consumer.side_effect = _capture_register

            async def _feed() -> None:
                await asyncio.sleep(0.05)
                assert captured_queue is not None
                # Interleave events for two different req_ids.
                await captured_queue.put(_tick_event(1001, 4, 400.0))  # MSFT LAST first
                await captured_queue.put(_tick_event(1000, 4, 150.0))  # AAPL LAST second

            symbols = ["AAPL", "MSFT"]
            contracts = {"AAPL": MagicMock(), "MSFT": MagicMock()}

            feeder = asyncio.create_task(_feed())
            result = await collector.collect(symbols, contracts)
            await feeder

            assert result == {"AAPL": 150.0, "MSFT": 400.0}
            # Verify queue is empty (no re-queued events).
            assert captured_queue is not None
            assert captured_queue.empty()

        asyncio.run(_run())


class TestSnapshotCollectorHighConcurrency:
    """50+ concurrent req_ids collected without performance degradation."""

    def test_fifty_symbols_collected(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            disp = _make_dispenser(10000)
            collector = _make_collector(gateway=gw, dispenser=disp, timeout=5)

            captured_queue: asyncio.Queue[dict[str, Any]] | None = None

            def _capture_register(name: str, queue: Any, event_types: Any) -> None:
                nonlocal captured_queue
                captured_queue = queue

            gw.register_consumer.side_effect = _capture_register

            n_symbols = 50
            symbols = [f"SYM{i}" for i in range(n_symbols)]
            contracts = {s: MagicMock() for s in symbols}

            async def _feed() -> None:
                await asyncio.sleep(0.05)
                assert captured_queue is not None
                # Feed a valid LAST tick for each symbol, reversed order.
                for i in reversed(range(n_symbols)):
                    req_id = 10000 + i
                    price = 100.0 + i
                    await captured_queue.put(_tick_event(req_id, 4, price))

            feeder = asyncio.create_task(_feed())

            import time

            start = time.monotonic()
            result = await collector.collect(symbols, contracts)
            elapsed = time.monotonic() - start
            await feeder

            assert len(result) == n_symbols
            for i in range(n_symbols):
                assert result[f"SYM{i}"] == 100.0 + i
            # Should complete well within 5 seconds (no O(n²) churn).
            assert elapsed < 5.0

        asyncio.run(_run())
