"""Mocked-boundary integration tests for IBKRGateway.

Full lifecycle flows with mocked EClient -- no live TWS connection.
Events injected directly into janus_queue.sync_q per mock-first pattern.
Validates: NFR-6.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway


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


def _get_all_events(mock_q: MagicMock) -> list[dict[str, Any]]:
    return [call[0][0] for call in mock_q.sync_q.put.call_args_list]


# == Lifecycle Integration Tests ============================================


class TestConnectDispatchDisconnect:
    """Full connect -> dispatch events -> disconnect lifecycle."""

    def test_connect_dispatch_single_event_disconnect(self) -> None:
        gw, mock_q = _make_gateway()

        event = {"type": "tick_price", "timestamp": datetime.now(tz=UTC), "price": 150.0}
        consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)

        async def _run() -> None:
            # Simulate connected state
            gw._connection_state = ConnectionState.CONNECTED
            gw.register_consumer("watcher", consumer_q, frozenset({"tick_price"}))

            # Feed one event then cancel dispatcher
            call_count = 0

            async def _get_then_cancel() -> dict[str, Any]:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return event
                raise asyncio.CancelledError

            mock_q.async_q.get = _get_then_cancel
            await gw.run_dispatcher()

            # Disconnect
            await gw.disconnect()

        asyncio.run(_run())

        assert consumer_q.qsize() == 1
        assert consumer_q.get_nowait()["price"] == 150.0
        assert gw._connection_state == ConnectionState.DISCONNECTED


class TestErrorEscalationIntegration:
    """Fatal global error -> reconnection trigger."""

    def test_fatal_error_while_connected_triggers_reconnecting(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED

        # Simulate a fatal global error
        gw.error(reqId=-1, errorTime=0, errorCode=326, errorString="fatal error")
        assert gw._connection_state == ConnectionState.RECONNECTING

    def test_halt_error_transitions_to_disconnected(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED

        gw.error(reqId=-1, errorTime=0, errorCode=10147, errorString="OrderId in use")
        assert gw._connection_state == ConnectionState.DISCONNECTED
        assert gw._intentional_disconnect is True


class TestKillSwitchIntegration:
    """Kill switch -> reqGlobalCancel -> outbound blocked."""

    def test_kill_switch_blocks_outbound_calls(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._kill_switch_event = asyncio.Event()

        async def _run() -> None:
            # Suppress reqGlobalCancel's internal error callback side effects
            with patch.object(type(gw).__mro__[2], "reqGlobalCancel"):
                gw._enqueue_kill_signal()
                await asyncio.sleep(0)  # Let call_soon_threadsafe execute

        asyncio.run(_run())

        # Outbound calls should raise (kill switch or state check)
        import pytest

        from src.core.errors import IBKRConnectionError

        with pytest.raises(IBKRConnectionError):
            asyncio.run(gw.request_positions())

    def test_kill_switch_during_reconnecting_aborts(self) -> None:
        gw, _ = _make_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()

        async def _run() -> None:
            with (
                patch.object(gw, "_is_in_daily_restart_window", return_value=False),
                patch("asyncio.sleep", return_value=None),
            ):
                await gw._reconnection_loop()

        asyncio.run(_run())
        assert gw._connection_state == ConnectionState.DISCONNECTED


class TestConsumerBackpressureIntegration:
    """Full queue on one consumer -> drop for that consumer, deliver to others."""

    def test_full_queue_drops_without_affecting_others(self) -> None:
        gw, mock_q = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED

        full_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        full_q.put_nowait({"type": "tick_price", "timestamp": datetime.now(tz=UTC)})
        ok_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)

        gw.register_consumer("full", full_q, frozenset({"tick_price"}))
        gw.register_consumer("ok", ok_q, frozenset({"tick_price"}))

        event = {"type": "tick_price", "timestamp": datetime.now(tz=UTC), "price": 200.0}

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

        # full_q: still has only its original event (dropped)
        assert full_q.qsize() == 1
        # ok_q: received the new event
        assert ok_q.qsize() == 1
        assert ok_q.get_nowait()["price"] == 200.0


class TestCallbackToJanusIntegration:
    """EWrapper callback -> event dict -> janus sync_q."""

    def test_tick_price_callback_pushes_to_sync_q(self) -> None:
        gw, mock_q = _make_gateway()
        gw.tickPrice(reqId=10001, tickType=4, price=152.75, attrib=None)

        events = _get_all_events(mock_q)
        assert len(events) >= 1
        assert events[-1]["type"] == "tick_price"
        assert events[-1]["price"] == 152.75

    def test_order_status_converts_decimal_fields(self) -> None:
        gw, mock_q = _make_gateway()
        gw.orderStatus(
            orderId=1,
            status="Filled",
            filled=Decimal("100"),
            remaining=Decimal("0"),
            avgFillPrice=150.0,
            permId=999,
            parentId=0,
            lastFillPrice=150.0,
            clientId=2,
            whyHeld="",
        )

        events = _get_all_events(mock_q)
        order_events = [e for e in events if e["type"] == "order_status"]
        assert len(order_events) == 1
        assert isinstance(order_events[0]["filled"], float)
        assert order_events[0]["filled"] == 100.0
