# Feature: tws-gateway-janus-bridge
# Property tests 1, 3, 5, 6, 9, 13
"""Property-based tests for IBKRGateway correctness invariants.

All tests use mocked ibapi — no live TWS connection required.
Async tests use asyncio.run() (no pytest-asyncio dependency).
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import IBKR_ERROR_POLICIES, IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import (
    KNOWN_EVENT_TYPES,
    ConnectionState,
    IBKRGateway,
)


# ── Shared helper ─────────────────────────────────────────────────────────────


def _make_gateway(
    *,
    trading_mode: str = "paper",
    client_id_live: int = 1,
    client_id_paper: int = 2,
) -> tuple[IBKRGateway, MagicMock]:
    """Construct an IBKRGateway with a mock janus queue."""
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": client_id_live,
            "client_id_paper": client_id_paper,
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


def _get_event(mock_queue: MagicMock) -> dict[str, Any]:
    """Extract the last event pushed to sync_q."""
    mock_queue.sync_q.put.assert_called()
    return mock_queue.sync_q.put.call_args[0][0]


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: Event Dict Schema Consistency
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty9EventDictSchemaConsistency:
    """# Feature: tws-gateway-janus-bridge, Property 9: Event Dict Schema Consistency"""

    def _invoke_callback(self, gw: IBKRGateway, mock_q: MagicMock, name: str) -> dict[str, Any]:
        mock_q.sync_q.put.reset_mock()
        _dispatch: dict[str, Any] = {
            "connectAck": lambda: gw.connectAck(),
            "nextValidId": lambda: gw.nextValidId(orderId=1),
            "connectionClosed": lambda: gw.connectionClosed(),
            "currentTime": lambda: gw.currentTime(time_=1700000000),
            "tickPrice": lambda: gw.tickPrice(reqId=1, tickType=4, price=150.0, attrib=None),
            "tickSize": lambda: gw.tickSize(reqId=1, tickType=5, size=Decimal("100")),
            "historicalData": lambda: gw.historicalData(
                reqId=1,
                bar=SimpleNamespace(
                    date="20240101",
                    open=100.0,
                    high=105.0,
                    low=99.0,
                    close=103.0,
                    volume=Decimal("1000"),
                    wap=Decimal("102.5"),
                    barCount=50,
                ),
            ),
            "historicalDataEnd": lambda: gw.historicalDataEnd(reqId=1, start="20240101", end="20240201"),
            "orderStatus": lambda: gw.orderStatus(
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
            ),
            "openOrder": lambda: gw.openOrder(
                orderId=1,
                contract=SimpleNamespace(conId=1, symbol="AAPL", secType="STK", exchange="SMART", currency="USD"),
                order=SimpleNamespace(
                    orderId=1, action="BUY", orderType="LMT", totalQuantity=Decimal("100"), lmtPrice=150.0, auxPrice=0.0
                ),
                orderState=SimpleNamespace(status="Submitted", commission=Decimal("1.0")),
            ),
            "openOrderEnd": lambda: gw.openOrderEnd(),
            "position": lambda: gw.position(
                account="DU123",
                contract=SimpleNamespace(conId=1, symbol="AAPL", secType="STK", exchange="SMART", currency="USD"),
                pos=Decimal("50"),
                avgCost=300.0,
            ),
            "positionEnd": lambda: gw.positionEnd(),
            "contractDetails": lambda: gw.contractDetails(reqId=1, contractDetails="details"),
            "contractDetailsEnd": lambda: gw.contractDetailsEnd(reqId=1),
            "error": lambda: gw.error(reqId=-1, errorTime=0, errorCode=2104, errorString="Farm connected"),
        }
        _dispatch[name]()
        return _get_event(mock_q)

    _ALL_CALLBACKS: ClassVar[list[str]] = [
        "connectAck",
        "nextValidId",
        "connectionClosed",
        "currentTime",
        "tickPrice",
        "tickSize",
        "historicalData",
        "historicalDataEnd",
        "orderStatus",
        "openOrder",
        "openOrderEnd",
        "position",
        "positionEnd",
        "contractDetails",
        "contractDetailsEnd",
        "error",
    ]

    @pytest.mark.parametrize("cb", _ALL_CALLBACKS)
    def test_property_9_event_has_type_in_known_set(self, cb: str) -> None:
        gw, mock_q = _make_gateway()
        event = self._invoke_callback(gw, mock_q, cb)
        assert "type" in event
        assert event["type"] in KNOWN_EVENT_TYPES

    @pytest.mark.parametrize("cb", _ALL_CALLBACKS)
    def test_property_9_event_has_utc_datetime_timestamp(self, cb: str) -> None:
        gw, mock_q = _make_gateway()
        event = self._invoke_callback(gw, mock_q, cb)
        assert "timestamp" in event
        ts = event["timestamp"]
        assert isinstance(ts, datetime)
        assert ts.tzinfo is not None


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Thread Boundary Integrity
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty1ThreadBoundaryIntegrity:
    """# Feature: tws-gateway-janus-bridge, Property 1: Thread Boundary Integrity"""

    def test_property_1_next_valid_id_preserves_order_id(self) -> None:
        gw, mock_q = _make_gateway()
        gw.nextValidId(orderId=42)
        assert _get_event(mock_q)["order_id"] == 42

    def test_property_1_tick_size_converts_decimal(self) -> None:
        gw, mock_q = _make_gateway()
        gw.tickSize(reqId=10001, tickType=5, size=Decimal("300"))
        event = _get_event(mock_q)
        assert event["size"] == 300.0
        assert isinstance(event["size"], float)

    def test_property_1_order_status_decimal_fields(self) -> None:
        gw, mock_q = _make_gateway()
        gw.orderStatus(
            orderId=1,
            status="Filled",
            filled=Decimal("100"),
            remaining=Decimal("0"),
            avgFillPrice=150.5,
            permId=999,
            parentId=0,
            lastFillPrice=150.5,
            clientId=2,
            whyHeld="",
        )
        event = _get_event(mock_q)
        assert isinstance(event["filled"], float)
        assert isinstance(event["remaining"], float)

    def test_property_1_error_preserves_all_fields(self) -> None:
        gw, mock_q = _make_gateway()
        gw.error(
            reqId=100,
            errorTime=1700000000,
            errorCode=201,
            errorString="Order rejected",
            advancedOrderRejectJson='{"r": 1}',
        )
        event = _get_event(mock_q)
        assert event["req_id"] == 100
        assert event["error_code"] == 201
        assert event["error_string"] == "Order rejected"
        assert event["advanced_order_reject_json"] == '{"r": 1}'


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Error Classification Determinism
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty5ErrorClassificationDeterminism:
    """# Feature: tws-gateway-janus-bridge, Property 5: Error Classification Determinism"""

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            (162, "transient"),
            (321, "transient"),
            (326, "fatal"),
            (354, "fatal"),
            (366, "informational"),
            (2104, "informational"),
            (2106, "informational"),
            (2158, "informational"),
            (2188, "informational"),
            (110, "informational"),
            (201, "fatal"),
            (202, "informational"),
            (203, "fatal"),
            (399, "transient"),
            (404, "informational"),
            (434, "transient"),
            (10147, "fatal"),
        ],
    )
    def test_property_5_classified_code(self, code: int, expected: str) -> None:
        assert IBKR_ERROR_POLICIES[code].severity == expected

    @given(code=st.integers(min_value=0, max_value=1999).filter(lambda c: c not in IBKR_ERROR_POLICIES))
    @settings(max_examples=50, deadline=None)
    def test_property_5_unclassified_below_2000_is_fatal(self, code: int) -> None:
        gw, mock_q = _make_gateway()
        gw.error(reqId=-1, errorTime=0, errorCode=code, errorString="x")
        assert _get_event(mock_q)["severity"] == "fatal"

    @given(code=st.integers(min_value=2000, max_value=99999).filter(lambda c: c not in IBKR_ERROR_POLICIES))
    @settings(max_examples=50, deadline=None)
    def test_property_5_unclassified_above_2000_is_informational(self, code: int) -> None:
        gw, mock_q = _make_gateway()
        gw.error(reqId=-1, errorTime=0, errorCode=code, errorString="x")
        assert _get_event(mock_q)["severity"] == "informational"


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Connection State Machine Validity
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty3ConnectionStateMachineValidity:
    """# Feature: tws-gateway-janus-bridge, Property 3: Connection State Machine Validity"""

    def test_property_3_initial_state_disconnected(self) -> None:
        gw, _ = _make_gateway()
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_property_3_connect_when_connected_raises(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        with pytest.raises(IBKRConnectionError, match="must be DISCONNECTED"):
            asyncio.run(gw.connect())

    def test_property_3_connect_when_connecting_raises(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTING
        with pytest.raises(IBKRConnectionError, match="must be DISCONNECTED"):
            asyncio.run(gw.connect())

    def test_property_3_connect_when_reconnecting_raises(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.RECONNECTING
        with pytest.raises(IBKRConnectionError, match="must be DISCONNECTED"):
            asyncio.run(gw.connect())

    def test_property_3_unexpected_close_transitions_to_reconnecting(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._intentional_disconnect = False
        gw.connectionClosed()
        assert gw._connection_state == ConnectionState.RECONNECTING

    def test_property_3_halt_error_transitions_to_disconnected(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=-1, errorTime=0, errorCode=10147, errorString="OrderId in use")
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_property_3_fatal_non_halt_transitions_to_reconnecting(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=-1, errorTime=0, errorCode=201, errorString="Order rejected")
        assert gw._connection_state == ConnectionState.RECONNECTING


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Graceful Disconnect Idempotency
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty6GracefulDisconnectIdempotency:
    """# Feature: tws-gateway-janus-bridge, Property 6: Graceful Disconnect Idempotency"""

    def test_property_6_disconnect_when_disconnected_is_noop(self) -> None:
        gw, _ = _make_gateway()
        asyncio.run(gw.disconnect())
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_property_6_double_disconnect_is_safe(self) -> None:
        async def _run() -> None:
            gw, _ = _make_gateway()
            gw._connection_state = ConnectionState.CONNECTED
            await gw.disconnect()
            assert gw._connection_state == ConnectionState.DISCONNECTED
            await gw.disconnect()
            assert gw._connection_state == ConnectionState.DISCONNECTED

        asyncio.run(_run())

    def test_property_6_triple_disconnect_is_safe(self) -> None:
        async def _run() -> None:
            gw, _ = _make_gateway()
            gw._connection_state = ConnectionState.CONNECTED
            await gw.disconnect()
            await gw.disconnect()
            await gw.disconnect()
            assert gw._connection_state == ConnectionState.DISCONNECTED

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Property 13: Config-Driven Connection Parameters
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty13ConfigDrivenConnectionParameters:
    """# Feature: tws-gateway-janus-bridge, Property 13: Config-Driven Connection Parameters"""

    def test_property_13_paper_mode_uses_client_id_paper(self) -> None:
        gw, _ = _make_gateway(trading_mode="paper", client_id_live=10, client_id_paper=20)
        assert gw._client_id == 20

    def test_property_13_live_mode_uses_client_id_live(self) -> None:
        gw, _ = _make_gateway(trading_mode="live", client_id_live=10, client_id_paper=20)
        assert gw._client_id == 10

    def test_property_13_host_and_port_from_config(self) -> None:
        gw, _ = _make_gateway()
        assert gw._host == "127.0.0.1"
        assert gw._port == 7497

    def test_property_13_connect_passes_correct_params(self) -> None:
        """EClient.connect() receives config-derived host, port, client_id."""
        gw, _ = _make_gateway(trading_mode="paper", client_id_live=10, client_id_paper=20)
        captured: list[tuple[str, int, int]] = []

        def _mock_connect(self_: Any, host: str, port: int, clientId: int) -> None:  # noqa: N803
            captured.append((host, port, clientId))

        async def _run() -> None:
            with (
                patch.object(type(gw).__mro__[2], "connect", _mock_connect),
                patch.object(type(gw), "isConnected", return_value=True),
                patch.object(type(gw), "serverVersion", return_value=180),
            ):

                async def _set_handshake() -> None:
                    await asyncio.sleep(0)
                    if gw._handshake_event is not None:
                        gw._handshake_event.set()
                        gw.managedAccounts("DU0000000")

                asyncio.get_event_loop().create_task(_set_handshake())
                await gw.connect()

        asyncio.run(_run())
        assert len(captured) == 1
        assert captured[0] == ("127.0.0.1", 7497, 20)


# ══════════════════════════════════════════════════════════════════════════════
# Property 12: Outbound Call Rejection When Not Connected
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty12OutboundCallRejection:
    """# Feature: tws-gateway-janus-bridge, Property 12: Outbound Call Rejection When Not Connected

    For any outbound method call and for any ConnectionState other than
    CONNECTED, the method shall raise IBKRConnectionError. Additionally,
    when kill_switch_event is set, the method shall raise IBKRConnectionError.
    """

    _OUTBOUND_METHODS: ClassVar[list[str]] = [
        "place_order",
        "cancel_order",
        "request_market_data",
        "cancel_market_data",
        "request_positions",
        "request_open_orders",
        "request_current_time",
        "request_global_cancel",
        "request_historical_data",
        "request_contract_details",
    ]

    _OUTBOUND_ARGS: ClassVar[dict[str, tuple[Any, ...]]] = {
        "place_order": (1, MagicMock(), MagicMock()),
        "cancel_order": (1,),
        "request_market_data": (1, MagicMock()),
        "cancel_market_data": (1,),
        "request_historical_data": (1, MagicMock(), "", "1 W", "5 mins", "TRADES", 1, 2, False),
        "request_contract_details": (1, MagicMock()),
    }

    @staticmethod
    def _build_args(method_name: str) -> tuple[Any, ...]:
        """Build minimal positional args for a given outbound method."""
        args_map: dict[str, tuple[Any, ...]] = {
            "place_order": (1, MagicMock(), MagicMock()),
            "cancel_order": (1,),
            "request_market_data": (1, MagicMock()),
            "cancel_market_data": (1,),
            "request_historical_data": (1, MagicMock(), "", "1 W", "5 mins", "TRADES", 1, 2, False),
            "request_contract_details": (1, MagicMock()),
        }
        return args_map.get(method_name, ())

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_property_12_rejects_when_not_connected(self, state: ConnectionState) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = state

        for method_name in self._OUTBOUND_METHODS:
            method = getattr(gw, method_name)
            args = self._build_args(method_name)

            with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
                asyncio.run(method(*args))

    def test_property_12_rejects_when_kill_switch_active(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()

        for method_name in self._OUTBOUND_METHODS:
            method = getattr(gw, method_name)
            args = self._build_args(method_name)

            with pytest.raises(IBKRConnectionError, match="kill switch"):
                asyncio.run(method(*args))


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Kill Switch Bypass Guarantee and Idempotency
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty7KillSwitchIdempotency:
    """# Feature: tws-gateway-janus-bridge, Property 7: Kill Switch Bypass Guarantee and Idempotency

    For any number of _enqueue_kill_signal() calls N >= 1, the
    kill_switch_event shall be set after the first call and remain set.
    reqGlobalCancel() shall be called at most once. Subsequent calls are no-ops.
    """

    def test_property_7_first_call_sets_event(self) -> None:
        gw, _ = _make_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._connection_state = ConnectionState.DISCONNECTED

        async def _run() -> None:
            gw._enqueue_kill_signal()
            await asyncio.sleep(0)  # Let call_soon_threadsafe callback execute

        asyncio.run(_run())
        assert gw._kill_switch_event.is_set()

    def test_property_7_subsequent_calls_are_noop(self) -> None:
        gw, mock_q = _make_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._connection_state = ConnectionState.DISCONNECTED

        async def _run() -> None:
            gw._enqueue_kill_signal()
            await asyncio.sleep(0)
            first_put_count = mock_q.sync_q.put.call_count

            gw._enqueue_kill_signal()
            gw._enqueue_kill_signal()
            # No additional events pushed after the first call
            assert mock_q.sync_q.put.call_count == first_put_count

        asyncio.run(_run())

    def test_property_7_req_global_cancel_called_when_connected(self) -> None:
        gw, _ = _make_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._connection_state = ConnectionState.CONNECTED

        cancel_calls: list[bool] = []

        def _mock_cancel(self_: Any, order_cancel: Any) -> None:
            cancel_calls.append(True)

        async def _run() -> None:
            with patch.object(type(gw).__mro__[2], "reqGlobalCancel", _mock_cancel):
                gw._enqueue_kill_signal()

        asyncio.run(_run())
        assert len(cancel_calls) == 1

    def test_property_7_req_global_cancel_not_called_when_disconnected(self) -> None:
        gw, _ = _make_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._connection_state = ConnectionState.DISCONNECTED

        cancel_calls: list[bool] = []

        def _mock_cancel(self_: Any, order_cancel: Any) -> None:
            cancel_calls.append(True)

        async def _run() -> None:
            with patch.object(type(gw).__mro__[2], "reqGlobalCancel", _mock_cancel):
                gw._enqueue_kill_signal()

        asyncio.run(_run())
        assert len(cancel_calls) == 0

    def test_property_7_event_pushed_to_janus(self) -> None:
        gw, mock_q = _make_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._connection_state = ConnectionState.DISCONNECTED

        async def _run() -> None:
            gw._enqueue_kill_signal()
            await asyncio.sleep(0)

        asyncio.run(_run())

        events = [call[0][0] for call in mock_q.sync_q.put.call_args_list]
        kill_events = [e for e in events if e.get("type") == "kill_switch_activated"]
        assert len(kill_events) == 1
        assert "source_thread" in kill_events[0]
