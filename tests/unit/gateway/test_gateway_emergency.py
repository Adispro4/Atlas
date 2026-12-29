# Feature: execution-manager-risk-gate
# Task 1.2: Unit tests for gateway emergency methods
"""Unit tests for the three emergency outbound methods added as Feature 4.4 prerequisites.

Tests verify:
  - ``_check_emergency_preconditions()`` raises ``IBKRConnectionError`` when
    disconnected but does NOT check the kill switch flag.
  - ``place_emergency_order()`` succeeds when the kill switch is active
    (unlike ``place_order()`` which raises), delegates to ``EClient.placeOrder``,
    acquires the rate limiter, and logs at CRITICAL.
  - ``request_emergency_global_cancel()`` succeeds when the kill switch is
    active, delegates to ``EClient.reqGlobalCancel``, and acquires the rate
    limiter.

All tests use mocked ibapi — no live TWS connection required.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_gateway(
    *,
    trading_mode: str = "paper",
) -> tuple[IBKRGateway, MagicMock]:
    """Construct an IBKRGateway with a mock janus queue.

    Mirrors the helper in test_gateway_outbound.py.
    """
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 10,
            "trading_mode": trading_mode,
        },
    )
    mock_queue = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    dispenser = RequestIdDispenser(start_id=1000)
    context = LiveContext(config=config, janus_queue=mock_queue, request_id_dispenser=dispenser)
    return IBKRGateway(context), mock_queue


def _make_connected_gateway(
    *,
    rate_limiter: Any = None,
    kill_switch_set: bool = False,
) -> tuple[IBKRGateway, MagicMock]:
    """Return a gateway in CONNECTED state with optional rate limiter and kill switch."""
    gw, mock_q = _make_gateway()
    gw._connection_state = ConnectionState.CONNECTED
    if rate_limiter is not None:
        gw._rate_limiter = rate_limiter
    if kill_switch_set:
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()
    return gw, mock_q


# ══════════════════════════════════════════════════════════════════════════════
# _check_emergency_preconditions() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestCheckEmergencyPreconditions:
    """Tests for IBKRGateway._check_emergency_preconditions()."""

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_raises_when_not_connected(self, state: ConnectionState) -> None:
        """Non-CONNECTED states raise IBKRConnectionError."""
        gw, _ = _make_gateway()
        gw._connection_state = state

        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            gw._check_emergency_preconditions("test_method")

    def test_passes_when_connected(self) -> None:
        """CONNECTED state passes without exception."""
        gw, _ = _make_connected_gateway()
        gw._check_emergency_preconditions("test_method")

    def test_passes_when_kill_switch_active(self) -> None:
        """Kill switch active does NOT cause rejection — this is the key difference."""
        gw, _ = _make_connected_gateway(kill_switch_set=True)
        # Must NOT raise — emergency preconditions skip kill switch check
        gw._check_emergency_preconditions("test_method")

    def test_error_message_includes_method_name(self) -> None:
        """Error message contains the method name for diagnostics."""
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.DISCONNECTED

        with pytest.raises(IBKRConnectionError, match="my_emergency_method"):
            gw._check_emergency_preconditions("my_emergency_method")

    def test_error_message_includes_connection_state(self) -> None:
        """Error message includes the current connection state value."""
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.RECONNECTING

        with pytest.raises(IBKRConnectionError, match="RECONNECTING"):
            gw._check_emergency_preconditions("test_method")


# ══════════════════════════════════════════════════════════════════════════════
# place_emergency_order() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestPlaceEmergencyOrder:
    """Tests for IBKRGateway.place_emergency_order()."""

    # ── Core behaviour: succeeds when kill switch is set ─────────────────

    def test_succeeds_when_kill_switch_active(self) -> None:
        """Emergency orders bypass the kill switch — this is the primary contract."""
        gw, _ = _make_connected_gateway(kill_switch_set=True)
        mock_contract = MagicMock(symbol="AAPL")
        mock_order = MagicMock(action="SELL", orderType="MKT PRT")

        with patch("src.gateway.gateway.EClient.placeOrder") as mock_place:
            asyncio.run(gw.place_emergency_order(42, mock_contract, mock_order))

        mock_place.assert_called_once_with(gw, 42, mock_contract, mock_order)

    # ── Contrast: regular place_order raises when kill switch is set ─────

    def test_regular_place_order_raises_when_kill_switch_active(self) -> None:
        """Confirm the standard method DOES block — validates the distinction."""
        gw, _ = _make_connected_gateway(kill_switch_set=True)

        with pytest.raises(IBKRConnectionError, match="kill switch"):
            asyncio.run(gw.place_order(42, MagicMock(), MagicMock()))

    # ── Precondition: disconnected → IBKRConnectionError ─────────────────

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_raises_when_not_connected(self, state: ConnectionState) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = state

        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            asyncio.run(gw.place_emergency_order(1, MagicMock(), MagicMock()))

    # ── EClient delegation: parameter passthrough ────────────────────────

    def test_delegates_to_eclient_with_exact_params(self) -> None:
        """EClient.placeOrder called with (self, order_id, contract, order)."""
        gw, _ = _make_connected_gateway()
        mock_contract = MagicMock()
        mock_order = MagicMock()

        with patch("src.gateway.gateway.EClient.placeOrder") as mock_place:
            asyncio.run(gw.place_emergency_order(99, mock_contract, mock_order))

        mock_place.assert_called_once_with(gw, 99, mock_contract, mock_order)

    # ── Rate limiter is still acquired ───────────────────────────────────

    def test_rate_limiter_awaited(self) -> None:
        """Emergency orders still acquire a rate limiter token."""
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter)

        with patch("src.gateway.gateway.EClient.placeOrder"):
            asyncio.run(gw.place_emergency_order(1, MagicMock(), MagicMock()))

        mock_limiter.acquire.assert_awaited_once()

    def test_rate_limiter_awaited_with_kill_switch_active(self) -> None:
        """Rate limiter still acquired even when kill switch is set."""
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter, kill_switch_set=True)

        with patch("src.gateway.gateway.EClient.placeOrder"):
            asyncio.run(gw.place_emergency_order(1, MagicMock(), MagicMock()))

        mock_limiter.acquire.assert_awaited_once()

    # ── Logging at CRITICAL level ────────────────────────────────────────

    def test_logs_at_critical_level(self) -> None:
        """Emergency orders log at CRITICAL (not INFO like regular orders)."""
        gw, _ = _make_connected_gateway()
        mock_contract = MagicMock(symbol="SPY")
        mock_order = MagicMock(action="SELL", orderType="MKT PRT")

        with (
            patch("src.gateway.gateway.EClient.placeOrder"),
            patch("src.gateway.gateway.logger") as mock_logger,
        ):
            asyncio.run(gw.place_emergency_order(7, mock_contract, mock_order))

        mock_logger.critical.assert_called_once()
        log_args = mock_logger.critical.call_args
        assert "EMERGENCY" in log_args[0][0]
        assert log_args[1]["extra"] == {"domain": "[SYSTEM.CORE]"}

    # ── Precondition method name ─────────────────────────────────────────

    def test_precondition_receives_method_name(self) -> None:
        """_check_emergency_preconditions called with 'place_emergency_order'."""
        gw, _ = _make_connected_gateway()

        with (
            patch.object(gw, "_check_emergency_preconditions") as mock_check,
            patch("src.gateway.gateway.EClient.placeOrder"),
        ):
            asyncio.run(gw.place_emergency_order(1, MagicMock(), MagicMock()))

        mock_check.assert_called_once_with("place_emergency_order")


# ══════════════════════════════════════════════════════════════════════════════
# request_emergency_global_cancel() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRequestEmergencyGlobalCancel:
    """Tests for IBKRGateway.request_emergency_global_cancel()."""

    # ── Core behaviour: succeeds when kill switch is set ─────────────────

    def test_succeeds_when_kill_switch_active(self) -> None:
        """Emergency global cancel bypasses the kill switch."""
        gw, _ = _make_connected_gateway(kill_switch_set=True)

        with patch("src.gateway.gateway.EClient.reqGlobalCancel") as mock_cancel:
            asyncio.run(gw.request_emergency_global_cancel())

        mock_cancel.assert_called_once()

    # ── Contrast: regular request_global_cancel raises when kill switch is set

    def test_regular_global_cancel_raises_when_kill_switch_active(self) -> None:
        """Confirm the standard method DOES block — validates the distinction."""
        gw, _ = _make_connected_gateway(kill_switch_set=True)

        with pytest.raises(IBKRConnectionError, match="kill switch"):
            asyncio.run(gw.request_global_cancel())

    # ── Precondition: disconnected → IBKRConnectionError ─────────────────

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_raises_when_not_connected(self, state: ConnectionState) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = state

        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            asyncio.run(gw.request_emergency_global_cancel())

    # ── EClient delegation ───────────────────────────────────────────────

    def test_delegates_to_eclient_req_global_cancel(self) -> None:
        """EClient.reqGlobalCancel called with (self, OrderCancel())."""
        gw, _ = _make_connected_gateway()

        with patch("src.gateway.gateway.EClient.reqGlobalCancel") as mock_cancel:
            asyncio.run(gw.request_emergency_global_cancel())

        mock_cancel.assert_called_once()
        # Verify the OrderCancel argument is an ibapi OrderCancel instance
        call_args = mock_cancel.call_args[0]
        assert call_args[0] is gw  # self
        assert type(call_args[1]).__name__ == "OrderCancel"

    # ── Rate limiter is still acquired ───────────────────────────────────

    def test_rate_limiter_awaited(self) -> None:
        """Emergency global cancel still acquires a rate limiter token."""
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter)

        with patch("src.gateway.gateway.EClient.reqGlobalCancel"):
            asyncio.run(gw.request_emergency_global_cancel())

        mock_limiter.acquire.assert_awaited_once()

    def test_rate_limiter_awaited_with_kill_switch_active(self) -> None:
        """Rate limiter still acquired even when kill switch is set."""
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter, kill_switch_set=True)

        with patch("src.gateway.gateway.EClient.reqGlobalCancel"):
            asyncio.run(gw.request_emergency_global_cancel())

        mock_limiter.acquire.assert_awaited_once()

    # ── Precondition method name ─────────────────────────────────────────

    def test_precondition_receives_method_name(self) -> None:
        """_check_emergency_preconditions called with 'request_emergency_global_cancel'."""
        gw, _ = _make_connected_gateway()

        with (
            patch.object(gw, "_check_emergency_preconditions") as mock_check,
            patch("src.gateway.gateway.EClient.reqGlobalCancel"),
        ):
            asyncio.run(gw.request_emergency_global_cancel())

        mock_check.assert_called_once_with("request_emergency_global_cancel")
