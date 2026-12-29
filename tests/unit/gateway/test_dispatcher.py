# Feature: tws-gateway-janus-bridge
# Property 2: Consumer Fan-Out Completeness
# Property 8: Consumer Backpressure Isolation
"""Unit and property tests for dispatcher fan-out, registration, deregistration.

All tests use mocked ibapi -- no live TWS connection required.
Validates: Req 8.1-8.8, DN-1.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import IBKRGateway


# -- Shared helper ----------------------------------------------------------


def _make_gateway() -> tuple[IBKRGateway, MagicMock]:
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 10,
            "trading_mode": "paper",
        },
    )
    mock_q = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()
    mock_q.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    ctx = LiveContext(config=config, janus_queue=mock_q, request_id_dispenser=RequestIdDispenser())
    return IBKRGateway(ctx), mock_q


def _make_event(event_type: str = "tick_price") -> dict[str, Any]:
    return {"type": event_type, "timestamp": datetime.now(tz=UTC)}


# == Registration Tests =====================================================


class TestRegisterConsumer:
    def test_valid_registration(self) -> None:
        gw, _ = _make_gateway()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        gw.register_consumer("test_consumer", q, frozenset({"tick_price"}))
        assert "test_consumer" in gw._consumers
        assert gw._consumers["test_consumer"].queue is q

    def test_duplicate_name_raises(self) -> None:
        gw, _ = _make_gateway()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        gw.register_consumer("dup", q, frozenset({"tick_price"}))
        with pytest.raises(ValueError, match="already registered"):
            gw.register_consumer("dup", asyncio.Queue(), frozenset({"tick_size"}))

    def test_invalid_name_empty_raises(self) -> None:
        gw, _ = _make_gateway()
        with pytest.raises(ValueError, match="Invalid consumer name"):
            gw.register_consumer("", asyncio.Queue(), frozenset({"tick_price"}))

    def test_invalid_name_uppercase_raises(self) -> None:
        gw, _ = _make_gateway()
        with pytest.raises(ValueError, match="Invalid consumer name"):
            gw.register_consumer("Bad_Name", asyncio.Queue(), frozenset({"tick_price"}))

    def test_invalid_name_starts_with_digit_raises(self) -> None:
        gw, _ = _make_gateway()
        with pytest.raises(ValueError, match="Invalid consumer name"):
            gw.register_consumer("1bad", asyncio.Queue(), frozenset({"tick_price"}))

    def test_unknown_event_types_raises(self) -> None:
        gw, _ = _make_gateway()
        with pytest.raises(ValueError, match="Unknown event types"):
            gw.register_consumer("test", asyncio.Queue(), frozenset({"tick_price", "bogus_event"}))

    def test_unknown_types_listed_in_error(self) -> None:
        gw, _ = _make_gateway()
        with pytest.raises(ValueError, match="bogus") as exc_info:
            gw.register_consumer("test", asyncio.Queue(), frozenset({"bogus"}))
        assert "bogus" in str(exc_info.value)

    def test_empty_event_types_accepted(self) -> None:
        gw, _ = _make_gateway()
        gw.register_consumer("empty_filter", asyncio.Queue(), frozenset())
        assert "empty_filter" in gw._consumers


class TestDeregisterConsumer:
    def test_removes_registered_consumer(self) -> None:
        gw, _ = _make_gateway()
        gw.register_consumer("to_remove", asyncio.Queue(), frozenset({"tick_price"}))
        gw.deregister_consumer("to_remove")
        assert "to_remove" not in gw._consumers

    def test_noop_for_nonexistent(self) -> None:
        gw, _ = _make_gateway()
        gw.deregister_consumer("nonexistent")  # Should not raise


# == Fan-Out Tests ==========================================================


class TestDispatcherFanOut:
    """Tests that run_dispatcher delivers events to correct consumers."""

    def test_property_2_fan_out_to_matching_consumer(self) -> None:
        """# Feature: tws-gateway-janus-bridge, Property 2: Consumer Fan-Out Completeness"""
        gw, mock_q = _make_gateway()

        consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
        gw.register_consumer("price_watcher", consumer_q, frozenset({"tick_price"}))

        event = _make_event("tick_price")

        async def _run() -> None:
            # Feed one event then cancel
            mock_q.async_q.get = MagicMock(side_effect=[event, asyncio.CancelledError()])
            # Use wait_for to wrap the get call
            original_get = mock_q.async_q.get

            async def _fake_get() -> dict[str, Any]:
                result = original_get()
                if isinstance(result, BaseException):
                    raise result
                return result

            mock_q.async_q.get = _fake_get
            await gw.run_dispatcher()

        asyncio.run(_run())
        assert consumer_q.qsize() == 1
        assert consumer_q.get_nowait() is event

    def test_property_2_no_delivery_to_non_matching_consumer(self) -> None:
        """Consumer subscribed to 'error' does not receive 'tick_price' events."""
        gw, mock_q = _make_gateway()

        error_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
        gw.register_consumer("error_watcher", error_q, frozenset({"error"}))

        event = _make_event("tick_price")

        async def _run() -> None:
            async def _fake_get() -> dict[str, Any]:
                raise asyncio.CancelledError

            call_count = 0

            async def _get_then_cancel() -> dict[str, Any]:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return event
                raise asyncio.CancelledError

            mock_q.async_q.get = _get_then_cancel
            await gw.run_dispatcher()

        asyncio.run(_run())
        assert error_q.qsize() == 0

    def test_property_2_multiple_consumers_receive_same_event(self) -> None:
        """Two consumers subscribed to same type both receive the event."""
        gw, mock_q = _make_gateway()

        q1: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
        q2: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
        gw.register_consumer("consumer_a", q1, frozenset({"tick_price"}))
        gw.register_consumer("consumer_b", q2, frozenset({"tick_price", "error"}))

        event = _make_event("tick_price")

        async def _run() -> None:
            call_count = 0

            async def _get_then_cancel() -> dict[str, Any]:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return event
                raise asyncio.CancelledError

            mock_q.async_q.get = _get_then_cancel
            await gw.run_dispatcher()

        asyncio.run(_run())
        assert q1.qsize() == 1
        assert q2.qsize() == 1

    def test_property_8_backpressure_isolation(self) -> None:
        """# Feature: tws-gateway-janus-bridge, Property 8: Consumer Backpressure Isolation

        A full queue on consumer A does not prevent delivery to consumer B.
        """
        gw, mock_q = _make_gateway()

        full_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        full_q.put_nowait(_make_event("tick_price"))  # Fill it
        ok_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)

        gw.register_consumer("full_consumer", full_q, frozenset({"tick_price"}))
        gw.register_consumer("ok_consumer", ok_q, frozenset({"tick_price"}))

        event = _make_event("tick_price")

        async def _run() -> None:
            call_count = 0

            async def _get_then_cancel() -> dict[str, Any]:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return event
                raise asyncio.CancelledError

            mock_q.async_q.get = _get_then_cancel
            await gw.run_dispatcher()

        asyncio.run(_run())
        # full_q still has only its original event (drop for this consumer)
        assert full_q.qsize() == 1
        # ok_q received the new event
        assert ok_q.qsize() == 1
