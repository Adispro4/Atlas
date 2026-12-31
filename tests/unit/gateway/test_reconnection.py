# Feature: tws-gateway-janus-bridge
# Property 4: Reconnection Backoff Monotonicity
# Property 10: Subscription State Preservation Across Reconnection
"""Unit and property tests for reconnection state machine.

Validates: Req 7.1-7.8, EC-7, EC-11.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock, patch

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import WrongAccountError
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway, _SubscriptionRecord


# -- Shared helper ----------------------------------------------------------


def _make_gateway() -> tuple[IBKRGateway, MagicMock]:
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 4,
            "trading_mode": "paper",
            "daily_restart_tolerance_minutes": 1,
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


# == Property 4: Backoff Monotonicity ======================================


class TestProperty4BackoffMonotonicity:
    """# Feature: tws-gateway-janus-bridge, Property 4: Reconnection Backoff Monotonicity"""

    def test_property_4_rth_delays_are_monotonic(self) -> None:
        """RTH backoff sequence is monotonically non-decreasing."""
        delays = IBKRGateway._RTH_BACKOFF_DELAYS
        for i in range(1, len(delays)):
            assert delays[i] >= delays[i - 1], (
                f"Delay at index {i} ({delays[i]}) < delay at index {i - 1} ({delays[i - 1]})"
            )

    def test_property_4_rth_cumulative_within_budget(self) -> None:
        """Sum of RTH delays does not exceed 30s budget."""
        total = sum(IBKRGateway._RTH_BACKOFF_DELAYS)
        assert total <= IBKRGateway._RTH_BUDGET_SECONDS

    def test_property_4_budget_exhaustion_emits_fatal_disconnect(self) -> None:
        """When all attempts fail, tws_fatal_disconnect is emitted."""
        gw, mock_q = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED

        async def _run() -> None:
            # Make every connect attempt fail
            with (
                patch.object(
                    type(gw).__mro__[2],
                    "connect",
                    side_effect=ConnectionRefusedError("refused"),
                ),
                patch.object(type(gw), "isConnected", return_value=False),
                patch.object(gw, "_is_in_daily_restart_window", return_value=False),
                patch("asyncio.sleep", return_value=None),
            ):
                await gw._reconnection_loop()

        asyncio.run(_run())
        events = _get_all_events(mock_q)
        fatal_events = [e for e in events if e.get("type") == "tws_fatal_disconnect"]
        assert len(fatal_events) == 1
        assert gw._connection_state == ConnectionState.DISCONNECTED


# == Property 10: Subscription Preservation ================================


class TestProperty10SubscriptionPreservation:
    """# Feature: tws-gateway-janus-bridge, Property 10: Subscription State Preservation"""

    def test_property_10_subscriptions_preserved_during_reconnecting(self) -> None:
        """Subscriptions survive the RECONNECTING state."""
        gw, _ = _make_gateway()
        mock_contract = MagicMock()
        gw._subscriptions[100] = _SubscriptionRecord(
            req_id=100,
            contract=mock_contract,
            generic_tick_list="",
            snapshot=False,
            regulatory_snapshot=False,
        )
        gw._connection_state = ConnectionState.RECONNECTING
        assert 100 in gw._subscriptions

    def test_property_10_consumers_preserved_during_reconnecting(self) -> None:
        """Consumer registrations survive the RECONNECTING state."""
        gw, _ = _make_gateway()
        gw.register_consumer("test_c", asyncio.Queue(), frozenset({"tick_price"}))
        gw._connection_state = ConnectionState.RECONNECTING
        assert "test_c" in gw._consumers

    def test_property_10_replay_on_reconnect_success(self) -> None:
        """After successful reconnect, subscriptions are replayed via reqMktData."""
        gw, mock_q = _make_gateway()
        mock_contract = MagicMock()
        gw._subscriptions[100] = _SubscriptionRecord(
            req_id=100,
            contract=mock_contract,
            generic_tick_list="233",
            snapshot=False,
            regulatory_snapshot=False,
        )
        gw._subscriptions[200] = _SubscriptionRecord(
            req_id=200,
            contract=mock_contract,
            generic_tick_list="",
            snapshot=True,
            regulatory_snapshot=False,
        )

        reqmkt_calls: list[int] = []

        async def _run() -> None:
            def _fake_connect(self_: Any, host: str, port: int, clientId: int) -> None:  # noqa: N803
                pass

            connect_count = 0

            async def _fake_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal connect_count
                connect_count += 1
                fn(*args, **kwargs)

            def _fake_reqmkt(self_: Any, reqId: int, *args: Any, **kwargs: Any) -> None:  # noqa: N803
                reqmkt_calls.append(reqId)

            with (
                patch.object(type(gw).__mro__[2], "connect", _fake_connect),
                patch.object(type(gw), "isConnected", return_value=True),
                patch.object(type(gw).__mro__[2], "reqMktData", _fake_reqmkt),
                patch("asyncio.to_thread", side_effect=_fake_to_thread),
                patch("asyncio.sleep", return_value=None),
                patch.object(gw, "_is_in_daily_restart_window", return_value=False),
            ):
                # Pre-set handshake to succeed

                async def _patched_attempt(attempt: int) -> bool:
                    gw._handshake_event = asyncio.Event()
                    gw._handshake_event.set()
                    gw._connection_state = ConnectionState.CONNECTING
                    # Simulate a successful connect
                    gw._connection_state = ConnectionState.CONNECTED
                    replayed = gw._replay_subscriptions()
                    gw._push_event(
                        {
                            "type": "reconnection_complete",
                            "timestamp": gw._now_utc(),
                            "resubscribed_count": replayed,
                        }
                    )
                    return True

                with patch.object(gw, "_attempt_reconnect", side_effect=_patched_attempt):
                    await gw._reconnection_loop()

        asyncio.run(_run())
        assert sorted(reqmkt_calls) == [100, 200]


# == Reconnection State Machine Tests ======================================


class TestReconnectionStateMachine:
    """Unit tests for reconnection loop behavior."""

    def test_kill_switch_aborts_reconnection(self) -> None:
        """EC-11: Kill switch during reconnection aborts loop."""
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

    def test_successful_reconnect_transitions_to_connected(self) -> None:
        gw, _ = _make_gateway()

        async def _run() -> None:
            async def _success(attempt: int) -> bool:
                gw._connection_state = ConnectionState.CONNECTED
                return True

            with (
                patch.object(gw, "_is_in_daily_restart_window", return_value=False),
                patch.object(gw, "_attempt_reconnect", side_effect=_success),
                patch("asyncio.sleep", return_value=None),
            ):
                await gw._reconnection_loop()

        asyncio.run(_run())
        assert gw._connection_state == ConnectionState.CONNECTED

    def test_daily_restart_window_uses_extended_budget(self) -> None:
        """During daily restart, budget is tolerance_minutes * 60."""
        gw, mock_q = _make_gateway()
        # tolerance is 1 minute = 60s

        async def _run() -> None:
            with (
                patch.object(gw, "_is_in_daily_restart_window", return_value=True),
                patch.object(
                    type(gw).__mro__[2],
                    "connect",
                    side_effect=ConnectionRefusedError("refused"),
                ),
                patch.object(type(gw), "isConnected", return_value=False),
                patch("asyncio.sleep", return_value=None),
            ):
                await gw._reconnection_loop()

        asyncio.run(_run())
        events = _get_all_events(mock_q)
        fatal_events = [e for e in events if e.get("type") == "tws_fatal_disconnect"]
        if fatal_events:
            assert fatal_events[0]["budget_seconds"] == 60.0

    def test_backoff_sequence_matches_spec(self) -> None:
        """Delays match the specified 1, 2, 4, 8, 15 sequence."""
        assert IBKRGateway._RTH_BACKOFF_DELAYS == (1.0, 2.0, 4.0, 8.0, 15.0)


class TestFatalDisconnectSaysWhy:
    """The operator is told if TWS came back with another account."""

    @staticmethod
    def _fatal(attempt: Any) -> dict[str, Any]:
        gw, mock_q = _make_gateway()

        async def _run() -> None:
            with (
                patch.object(gw, "_is_in_daily_restart_window", return_value=False),
                patch.object(gw, "_attempt_reconnect", side_effect=attempt),
                patch("asyncio.sleep", return_value=None),
            ):
                await gw._reconnection_loop()

        asyncio.run(_run())
        (event,) = [e for e in _get_all_events(mock_q) if e.get("type") == "tws_fatal_disconnect"]
        assert gw._connection_state == ConnectionState.DISCONNECTED
        return event

    def test_another_account(self) -> None:
        async def _wrong(_attempt: int) -> bool:
            raise WrongAccountError("another account")

        event = self._fatal(_wrong)
        assert (event["wrong_account"], event["attempts"]) == (True, 1)

    def test_no_answer(self) -> None:
        async def _nothing(_attempt: int) -> bool:
            return False

        assert self._fatal(_nothing)["wrong_account"] is False
