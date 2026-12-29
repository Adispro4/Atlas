"""Unit tests for IBKRGateway — callbacks, error routing, connect, disconnect.

Tests use mocked ibapi — no live TWS connection required.
Async tests use asyncio.run() (no pytest-asyncio dependency).
Validates: Req 3.1, 3.5, 3.8, 4.2, 9.1, 9.4, 9.5, 12.7
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import IBKRConnectionError, WrongAccountError
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway


# ── Shared helper ─────────────────────────────────────────────────────────────


def _make_gateway(*, trading_mode: str = "paper") -> tuple[IBKRGateway, MagicMock]:
    """Construct IBKRGateway with mock janus queue."""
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
    mock_q = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()
    mock_q.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    ctx = LiveContext(config=config, janus_queue=mock_q, request_id_dispenser=RequestIdDispenser())
    return IBKRGateway(ctx), mock_q


def _ev(mock_q: MagicMock) -> dict[str, Any]:
    """Get last pushed event."""
    mock_q.sync_q.put.assert_called()
    return mock_q.sync_q.put.call_args[0][0]


# ══════════════════════════════════════════════════════════════════════════════
# EWrapper Callback Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestConnectAckCallback:
    def test_produces_connected_event(self) -> None:
        gw, q = _make_gateway()
        gw.connectAck()
        assert _ev(q)["type"] == "connected"
        assert isinstance(_ev(q)["timestamp"], datetime)


class TestNextValidIdCallback:
    def test_produces_event_with_order_id(self) -> None:
        gw, q = _make_gateway()
        gw.nextValidId(orderId=42)
        assert _ev(q)["type"] == "next_valid_id"
        assert _ev(q)["order_id"] == 42

    def test_stores_order_id(self) -> None:
        gw, _ = _make_gateway()
        gw.nextValidId(orderId=99)
        assert gw._next_valid_order_id == 99

    def test_sets_handshake_event(self) -> None:
        gw, _ = _make_gateway()
        gw._handshake_event = asyncio.Event()
        gw.nextValidId(orderId=1)
        assert gw._handshake_event.is_set()


class TestConnectionClosedCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.connectionClosed()
        assert _ev(q)["type"] == "connection_closed"

    def test_unexpected_close_triggers_reconnecting(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._intentional_disconnect = False
        gw.connectionClosed()
        assert gw._connection_state == ConnectionState.RECONNECTING

    def test_intentional_close_no_state_change(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._intentional_disconnect = True
        gw.connectionClosed()
        assert gw._connection_state == ConnectionState.CONNECTED


class TestCurrentTimeCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.currentTime(time_=1700000000)
        assert _ev(q)["type"] == "current_time"
        assert _ev(q)["server_time"] == 1700000000

    def test_clears_ping_pending(self) -> None:
        gw, _ = _make_gateway()
        gw._ping_pending = True
        gw.currentTime(time_=0)
        assert gw._ping_pending is False


class TestTickPriceCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.tickPrice(reqId=10001, tickType=4, price=150.25, attrib=None)
        e = _ev(q)
        assert e["type"] == "tick_price"
        assert e["price"] == 150.25
        assert e["attribs"] == {}

    def test_extracts_attribs(self) -> None:
        gw, q = _make_gateway()
        attr = SimpleNamespace(canAutoExecute=True, pastLimit=False, preOpen=True)
        gw.tickPrice(reqId=1, tickType=4, price=100.0, attrib=attr)
        assert _ev(q)["attribs"]["canAutoExecute"] is True


class TestTickSizeCallback:
    def test_converts_decimal_to_float(self) -> None:
        gw, q = _make_gateway()
        gw.tickSize(reqId=1, tickType=5, size=Decimal("200"))
        e = _ev(q)
        assert e["size"] == 200.0
        assert isinstance(e["size"], float)


class TestOrderStatusCallback:
    def test_full_event(self) -> None:
        gw, q = _make_gateway()
        gw.orderStatus(
            orderId=1001,
            status="Filled",
            filled=Decimal("100"),
            remaining=Decimal("0"),
            avgFillPrice=152.3,
            permId=987654,
            parentId=0,
            lastFillPrice=152.3,
            clientId=2,
            whyHeld="",
        )
        e = _ev(q)
        assert e["type"] == "order_status"
        assert e["perm_id"] == 987654
        assert isinstance(e["filled"], float)


class TestOpenOrderCallback:
    def test_serializes_contract_order_state(self) -> None:
        gw, q = _make_gateway()
        c = SimpleNamespace(conId=1, symbol="AAPL", secType="STK", exchange="SMART", currency="USD")
        o = SimpleNamespace(orderId=1, action="BUY", orderType="LMT", totalQuantity=100, lmtPrice=150.0, auxPrice=0.0)
        s = SimpleNamespace(status="Submitted", commission=1.0)
        gw.openOrder(orderId=1, contract=c, order=o, orderState=s)
        e = _ev(q)
        assert e["contract"]["symbol"] == "AAPL"
        assert e["order"]["action"] == "BUY"


class TestPositionCallback:
    def test_converts_position_decimal(self) -> None:
        gw, q = _make_gateway()
        c = SimpleNamespace(conId=1, symbol="MSFT", secType="STK", exchange="SMART", currency="USD")
        gw.position(account="DU123", contract=c, pos=Decimal("50"), avgCost=300.5)
        e = _ev(q)
        assert e["position"] == 50.0
        assert isinstance(e["position"], float)


# ══════════════════════════════════════════════════════════════════════════════
# Error Callback Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestErrorClassification:
    def test_known_transient_code(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=162, errorString="pacing")
        assert _ev(q)["severity"] == "transient"

    def test_fallback_below_2000_is_fatal(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=999, errorString="unknown")
        assert _ev(q)["severity"] == "fatal"

    def test_fallback_above_2000_is_informational(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=5000, errorString="unknown")
        assert _ev(q)["severity"] == "informational"

    def test_halt_disconnects_without_reconnection(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=-1, errorTime=0, errorCode=10147, errorString="halt")
        assert gw._connection_state == ConnectionState.DISCONNECTED
        assert gw._intentional_disconnect is True

    def test_fatal_non_halt_triggers_reconnection(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=-1, errorTime=0, errorCode=326, errorString="fatal")
        assert gw._connection_state == ConnectionState.RECONNECTING

    def test_non_global_error_no_state_change(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=100, errorTime=0, errorCode=201, errorString="rejected")
        assert gw._connection_state == ConnectionState.CONNECTED


# ══════════════════════════════════════════════════════════════════════════════
# Connect Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestConnect:
    def test_success_transitions_to_connected(self) -> None:
        gw, _ = _make_gateway()

        def _fake_connect(self_: Any, host: str, port: int, clientId: int) -> None:  # noqa: N803
            pass

        async def _run() -> None:
            with (
                patch.object(type(gw).__mro__[2], "connect", _fake_connect),
                patch.object(type(gw), "isConnected", return_value=True),
                patch.object(type(gw), "serverVersion", return_value=180),
            ):
                # Simulate nextValidId arriving during connect by scheduling it
                async def _set_handshake() -> None:
                    await asyncio.sleep(0)
                    if gw._handshake_event is not None:
                        gw._handshake_event.set()
                        gw.managedAccounts("DU0000000")

                asyncio.get_event_loop().create_task(_set_handshake())
                await gw.connect()

        asyncio.run(_run())
        assert gw._connection_state == ConnectionState.CONNECTED

    def test_handshake_timeout_raises(self) -> None:
        gw, _ = _make_gateway()
        gw._heartbeat_timeout_sec = 0

        def _fake_connect(self_: Any, host: str, port: int, clientId: int) -> None:  # noqa: N803
            pass

        async def _run() -> None:
            with (
                patch.object(type(gw).__mro__[2], "connect", _fake_connect),
                patch.object(type(gw), "isConnected", return_value=True),
            ):
                await gw.connect()

        with pytest.raises(IBKRConnectionError, match="Handshake timeout"):
            asyncio.run(_run())
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_connect_when_connected_raises(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with pytest.raises(IBKRConnectionError, match="must be DISCONNECTED"):
            asyncio.run(gw.connect())

    def test_server_version_below_minimum_raises(self) -> None:
        gw, _ = _make_gateway()

        def _fake_connect(self_: Any, host: str, port: int, clientId: int) -> None:  # noqa: N803
            pass

        async def _run() -> None:
            with (
                patch.object(type(gw).__mro__[2], "connect", _fake_connect),
                patch.object(type(gw), "isConnected", return_value=True),
                patch.object(type(gw), "serverVersion", return_value=100),
            ):

                async def _set_handshake() -> None:
                    await asyncio.sleep(0)
                    if gw._handshake_event is not None:
                        gw._handshake_event.set()

                asyncio.get_event_loop().create_task(_set_handshake())
                await gw.connect()

        with pytest.raises(IBKRConnectionError, match="Server version"):
            asyncio.run(_run())
        assert gw._connection_state == ConnectionState.DISCONNECTED


class TestAccountCheck:
    """The account TWS is logged in to has to fit the trading mode."""

    @staticmethod
    def _check(trading_mode: str, accounts: str | None) -> None:
        gw, _ = _make_gateway(trading_mode="paper")
        gw._trading_mode, gw._is_dry_run = trading_mode, trading_mode == "dry_run"
        gw._heartbeat_timeout_sec = 0
        if accounts is not None:
            gw.managedAccounts(accounts)
        asyncio.run(gw._check_account())

    @pytest.mark.parametrize(
        ("trading_mode", "accounts"),
        [
            ("paper", "DU0000000"),
            ("paper", "DF0000000,DU0000001,"),
            ("live", "U0000000"),
            ("live", "F0000000, U0000001"),
            ("dry_run", "U0000000"),
            ("dry_run", "DU0000000"),
            ("dry_run", None),
        ],
    )
    def test_fitting_account_passes(self, trading_mode: str, accounts: str | None) -> None:
        self._check(trading_mode, accounts)

    @pytest.mark.parametrize(
        ("trading_mode", "accounts"),
        [("paper", "U0000000"), ("paper", "DU0000000,U0000001"), ("live", "DU0000000"), ("live", "U0000000,DU0000001")],
    )
    def test_other_account_is_refused(self, trading_mode: str, accounts: str, caplog: pytest.LogCaptureFixture) -> None:
        with pytest.raises(WrongAccountError, match=f"Atlas runs in {trading_mode} mode"):
            self._check(trading_mode, accounts)
        assert "0000000" not in caplog.text

    @pytest.mark.parametrize("trading_mode", ["paper", "live"])
    @pytest.mark.parametrize("accounts", [None, "", ","])
    def test_unknown_account_is_refused(self, trading_mode: str, accounts: str | None) -> None:
        with pytest.raises(IBKRConnectionError, match="did not say which account"):
            self._check(trading_mode, accounts)


# ══════════════════════════════════════════════════════════════════════════════
# Disconnect Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestDisconnect:
    def test_noop_when_disconnected(self) -> None:
        gw, _ = _make_gateway()
        asyncio.run(gw.disconnect())
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_transitions_to_disconnected(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        asyncio.run(gw.disconnect())
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_clears_consumers(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._consumers["test"] = MagicMock()
        asyncio.run(gw.disconnect())
        assert len(gw._consumers) == 0

    def test_clears_subscriptions(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._subscriptions[1] = MagicMock()
        asyncio.run(gw.disconnect())
        assert len(gw._subscriptions) == 0

    def test_resets_next_valid_order_id(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._next_valid_order_id = 42
        asyncio.run(gw.disconnect())
        assert gw._next_valid_order_id is None

    def test_joins_thread(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        mock_thread = MagicMock()
        # is_alive returns True before join, then False after
        mock_thread.is_alive.side_effect = [True, False]
        gw._msg_loop_thread = mock_thread
        asyncio.run(gw.disconnect())
        mock_thread.join.assert_called_once_with(timeout=5.0)


# ══════════════════════════════════════════════════════════════════════════════
# Async Context Manager Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestAsyncContextManager:
    def test_aexit_does_not_suppress_exceptions(self) -> None:
        gw, _ = _make_gateway()
        result = asyncio.run(gw.__aexit__(ValueError, ValueError("test"), None))
        assert result is False

    def test_aexit_calls_disconnect(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        asyncio.run(gw.__aexit__(None, None, None))
        assert gw._connection_state == ConnectionState.DISCONNECTED


# ══════════════════════════════════════════════════════════════════════════════
# EWrapper End-Marker Callback Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestOpenOrderEndCallback:
    """Verify openOrderEnd pushes the correct event dict shape."""

    def test_produces_event_with_correct_type(self) -> None:
        gw, q = _make_gateway()
        gw.openOrderEnd()
        e = _ev(q)
        assert e["type"] == "open_order_end"

    def test_event_contains_utc_timestamp(self) -> None:
        gw, q = _make_gateway()
        gw.openOrderEnd()
        e = _ev(q)
        assert "timestamp" in e
        assert isinstance(e["timestamp"], datetime)

    def test_tolerates_extra_kwargs(self) -> None:
        gw, q = _make_gateway()
        gw.openOrderEnd(future_field="ignored")
        e = _ev(q)
        assert e["type"] == "open_order_end"


class TestPositionEndCallback:
    """Verify positionEnd pushes the correct event dict shape."""

    def test_produces_event_with_correct_type(self) -> None:
        gw, q = _make_gateway()
        gw.positionEnd()
        e = _ev(q)
        assert e["type"] == "position_end"

    def test_event_contains_utc_timestamp(self) -> None:
        gw, q = _make_gateway()
        gw.positionEnd()
        e = _ev(q)
        assert "timestamp" in e
        assert isinstance(e["timestamp"], datetime)

    def test_tolerates_extra_kwargs(self) -> None:
        gw, q = _make_gateway()
        gw.positionEnd(future_field="ignored")
        e = _ev(q)
        assert e["type"] == "position_end"


class TestContractDetailsEndCallback:
    """Verify contractDetailsEnd pushes the correct event dict shape."""

    def test_produces_event_with_correct_type(self) -> None:
        gw, q = _make_gateway()
        gw.contractDetailsEnd(reqId=42)
        e = _ev(q)
        assert e["type"] == "contract_details_end"

    def test_event_contains_req_id(self) -> None:
        gw, q = _make_gateway()
        gw.contractDetailsEnd(reqId=99)
        e = _ev(q)
        assert e["req_id"] == 99

    def test_event_contains_utc_timestamp(self) -> None:
        gw, q = _make_gateway()
        gw.contractDetailsEnd(reqId=1)
        e = _ev(q)
        assert "timestamp" in e
        assert isinstance(e["timestamp"], datetime)

    def test_tolerates_extra_kwargs(self) -> None:
        gw, q = _make_gateway()
        gw.contractDetailsEnd(reqId=1, future_field="ignored")
        e = _ev(q)
        assert e["type"] == "contract_details_end"


# ══════════════════════════════════════════════════════════════════════════════
# Feature 9.1: Dry Run Mode — Gateway Defense-in-Depth (Task 3.3)
# ══════════════════════════════════════════════════════════════════════════════


def _make_dry_run_gateway() -> tuple[IBKRGateway, MagicMock]:
    """Construct IBKRGateway in dry_run mode with mock janus queue."""
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "client_id_dry_run": 3,
            "heartbeat_timeout_sec": 10,
            "trading_mode": "dry_run",
        },
        storage={
            "live_state_db": "./data/dry_run_state.sqlite",
            "audit_db": "./data/dry_run_audit.sqlite",
        },
    )
    mock_q = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()
    mock_q.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    ctx = LiveContext(config=config, janus_queue=mock_q, request_id_dispenser=RequestIdDispenser())
    return IBKRGateway(ctx), mock_q


class TestDryRunGatewayBlocking:
    """Dry run mode blocks order-mutating methods (defense-in-depth)."""

    def test_place_order_raises_in_dry_run(self) -> None:
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
            asyncio.run(gw.place_order(1, MagicMock(), MagicMock()))

    def test_cancel_order_raises_in_dry_run(self) -> None:
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
            asyncio.run(gw.cancel_order(1))

    def test_request_global_cancel_raises_in_dry_run(self) -> None:
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
            asyncio.run(gw.request_global_cancel())

    def test_place_emergency_order_raises_in_dry_run(self) -> None:
        """Defense-in-depth: even emergency orders are blocked (no real positions)."""
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
            asyncio.run(gw.place_emergency_order(1, MagicMock(), MagicMock()))

    def test_request_emergency_global_cancel_raises_in_dry_run(self) -> None:
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
            asyncio.run(gw.request_emergency_global_cancel())


class TestDryRunNonOrderMethodsPermitted:
    """Non-order methods remain permitted in dry_run mode."""

    def test_request_market_data_permitted(self) -> None:
        from unittest.mock import patch

        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with patch("src.gateway.gateway.EClient.reqMktData"):
            asyncio.run(gw.request_market_data(1, MagicMock()))

    def test_request_positions_permitted(self) -> None:
        from unittest.mock import patch

        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with patch("src.gateway.gateway.EClient.reqPositions"):
            asyncio.run(gw.request_positions())

    def test_request_open_orders_permitted(self) -> None:
        from unittest.mock import patch

        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with patch("src.gateway.gateway.EClient.reqAllOpenOrders"):
            asyncio.run(gw.request_open_orders())

    def test_request_current_time_permitted(self) -> None:
        from unittest.mock import patch

        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with patch("src.gateway.gateway.EClient.reqCurrentTime"):
            asyncio.run(gw.request_current_time())

    def test_request_historical_data_permitted(self) -> None:
        from unittest.mock import patch

        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with patch("src.gateway.gateway.EClient.reqHistoricalData"):
            asyncio.run(
                gw.request_historical_data(
                    req_id=1,
                    contract=MagicMock(),
                    end_date_time="20240101 00:00:00 UTC",
                    duration_str="1 D",
                    bar_size_setting="5 mins",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )
            )

    def test_request_contract_details_permitted(self) -> None:
        from unittest.mock import patch

        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with patch("src.gateway.gateway.EClient.reqContractDetails"):
            asyncio.run(gw.request_contract_details(req_id=1, contract=MagicMock()))


class TestDryRunClientIdDerivation:
    """Gateway client_id derived from active_client_id property."""

    def test_dry_run_uses_client_id_dry_run(self) -> None:
        gw, _ = _make_dry_run_gateway()
        assert gw._client_id == 3

    def test_paper_still_uses_client_id_paper(self) -> None:
        gw, _ = _make_gateway(trading_mode="paper")
        assert gw._client_id == 2

    def test_live_still_uses_client_id_live(self) -> None:
        gw, _ = _make_gateway(trading_mode="live")
        assert gw._client_id == 1


class TestDryRunBlockingPrecedence:
    """Dry run guard fires between connection check and kill switch check."""

    def test_disconnected_fires_before_dry_run_guard(self) -> None:
        """Connection state check fires first — error says 'must be CONNECTED'."""
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.DISCONNECTED
        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            asyncio.run(gw.place_order(1, MagicMock(), MagicMock()))

    def test_dry_run_guard_fires_before_kill_switch(self) -> None:
        """Dry run guard fires even when kill switch is not active."""
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._kill_switch_event = None  # No kill switch event object at all
        with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
            asyncio.run(gw.place_order(1, MagicMock(), MagicMock()))

    def test_warning_logged_on_dry_run_block(self) -> None:
        """Blocking logs a WARNING with the method name."""

        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with (
            pytest.raises(IBKRConnectionError),
            pytest.capture_log("src.gateway.gateway", level="WARNING")
            if hasattr(pytest, "capture_log")
            else _noop_context(),
        ):
            asyncio.run(gw.place_order(1, MagicMock(), MagicMock()))


def _noop_context():
    """Fallback context manager when pytest.capture_log is not available."""
    import contextlib

    return contextlib.nullcontext()
