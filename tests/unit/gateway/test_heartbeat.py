"""Unit tests for IBKRGateway._heartbeat_loop() -- two-phase dead-man's switch.

Validates: Req 10.1-10.8.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway


# -- Shared helper ----------------------------------------------------------


def _make_gateway(heartbeat_sec: int = 4) -> tuple[IBKRGateway, MagicMock]:
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": heartbeat_sec,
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


# == Heartbeat Tests ========================================================


class TestHeartbeatPassivePhase:
    """Phase 1: silence triggers reqCurrentTime() probe."""

    def test_sends_probe_after_half_timeout(self) -> None:
        gw, mock_q = _make_gateway(heartbeat_sec=4)
        gw._connection_state = ConnectionState.CONNECTED
        gw._last_event_timestamp = datetime.now(tz=UTC) - timedelta(seconds=5)

        probe_sent = False

        async def _run() -> None:
            nonlocal probe_sent
            iteration = 0

            original_sleep = asyncio.sleep

            async def _fast_sleep(delay: float) -> None:
                nonlocal iteration
                iteration += 1
                if iteration > 2:
                    raise asyncio.CancelledError
                await original_sleep(0)

            with (
                patch("asyncio.sleep", side_effect=_fast_sleep),
                patch.object(
                    type(gw).__mro__[2],
                    "reqCurrentTime",
                    lambda self_: setattr(self_, "_probe_called", True) or None,
                ),
            ):
                gw._probe_called = False  # type: ignore[attr-defined]
                await gw._heartbeat_loop()
                probe_sent = getattr(gw, "_probe_called", False)

        asyncio.run(_run())
        assert gw._ping_pending is True or probe_sent


class TestHeartbeatActivePhase:
    """Phase 2: continued silence after probe triggers heartbeat_timeout event."""

    def test_emits_heartbeat_timeout_event(self) -> None:
        gw, mock_q = _make_gateway(heartbeat_sec=4)
        gw._connection_state = ConnectionState.CONNECTED
        # Set old timestamp so both phases trigger
        gw._last_event_timestamp = datetime.now(tz=UTC) - timedelta(seconds=30)
        gw._ping_pending = True  # Already probed

        async def _run() -> None:
            iteration = 0

            async def _fast_sleep(delay: float) -> None:
                nonlocal iteration
                iteration += 1
                if iteration > 2:
                    raise asyncio.CancelledError

            with patch("asyncio.sleep", side_effect=_fast_sleep):
                await gw._heartbeat_loop()

        asyncio.run(_run())

        events = _get_all_events(mock_q)
        timeout_events = [e for e in events if e.get("type") == "heartbeat_timeout"]
        assert len(timeout_events) >= 1
        assert "silence_duration_seconds" in timeout_events[0]


class TestHeartbeatSuspension:
    """Heartbeat suspends during non-CONNECTED states (Req 10.7)."""

    def test_no_probe_when_disconnected(self) -> None:
        gw, mock_q = _make_gateway(heartbeat_sec=4)
        gw._connection_state = ConnectionState.DISCONNECTED
        gw._last_event_timestamp = datetime.now(tz=UTC) - timedelta(seconds=30)

        async def _run() -> None:
            iteration = 0

            async def _fast_sleep(delay: float) -> None:
                nonlocal iteration
                iteration += 1
                if iteration > 2:
                    raise asyncio.CancelledError

            with patch("asyncio.sleep", side_effect=_fast_sleep):
                await gw._heartbeat_loop()

        asyncio.run(_run())
        # No events should be pushed (suspended)
        events = _get_all_events(mock_q)
        timeout_events = [e for e in events if e.get("type") == "heartbeat_timeout"]
        assert len(timeout_events) == 0


class TestHeartbeatReset:
    """Inbound event resets timestamp (Req 10.6)."""

    def test_event_resets_timestamp(self) -> None:
        gw, _ = _make_gateway()
        old_ts = datetime.now(tz=UTC) - timedelta(seconds=100)
        gw._last_event_timestamp = old_ts
        gw._update_last_event_timestamp()
        assert gw._last_event_timestamp is not None
        assert gw._last_event_timestamp > old_ts


class TestHeartbeatCancellation:
    """Heartbeat cancelled during intentional disconnect (Req 10.8)."""

    def test_cancellation_is_clean(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED

        async def _run() -> None:
            task = asyncio.create_task(gw._heartbeat_loop())
            await asyncio.sleep(0.05)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(_run())
        # No exception should propagate
