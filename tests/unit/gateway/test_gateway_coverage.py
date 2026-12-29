"""Additional unit tests for IBKRGateway — EWrapper callbacks, debug validation, error routing.

Targets untested EWrapper callback stubs, debug-mode Pydantic validation
branches, and error() classification edge cases to raise gateway.py
coverage from 80% toward higher levels.

B-017 partial: gateway.py coverage gap.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock


if TYPE_CHECKING:
    import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import (
    _EVENT_TYPE_TO_MODEL,
    KNOWN_EVENT_TYPES,
    ConnectionState,
    IBKRGateway,
)


# ── Shared helper ─────────────────────────────────────────────────────────────


def _make_gateway(*, trading_mode: str = "paper", log_level: str = "INFO") -> tuple[IBKRGateway, MagicMock]:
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
        logging={"level": log_level, "retention_days": 90, "rotate_max_mb": 50},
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


def _all_events(mock_q: MagicMock) -> list[dict[str, Any]]:
    """Get all pushed events."""
    return [call[0][0] for call in mock_q.sync_q.put.call_args_list]


# ══════════════════════════════════════════════════════════════════════════════
# EWrapper Callback Coverage — execution reports, end markers, contract details
# ══════════════════════════════════════════════════════════════════════════════


class TestExecDetailsCallback:
    """Tests for execDetails EWrapper callback."""

    def test_produces_exec_details_event(self) -> None:
        gw, q = _make_gateway()
        contract = SimpleNamespace(conId=12345, symbol="AAPL", secType="STK", exchange="SMART", currency="USD")
        execution = SimpleNamespace(
            permId=999,
            orderId=42,
            execId="exec001",
            time="20240101 10:00:00",
            acctNumber="DU12345",
            exchange="SMART",
            side="BOT",
            shares=Decimal("100"),
            price=150.0,
            avgPrice=150.0,
            cumQty=Decimal("100"),
        )
        gw.execDetails(reqId=1, contract=contract, execution=execution)
        e = _ev(q)
        assert e["type"] == "exec_details"
        assert e["perm_id"] == 999
        assert e["order_id"] == 42
        assert e["exec_id"] == "exec001"
        assert e["shares"] == 100.0
        assert e["contract"]["symbol"] == "AAPL"

    def test_handles_missing_attributes(self) -> None:
        gw, q = _make_gateway()
        contract = SimpleNamespace()
        execution = SimpleNamespace()
        gw.execDetails(reqId=1, contract=contract, execution=execution)
        e = _ev(q)
        assert e["type"] == "exec_details"
        assert e["contract"]["conId"] == 0
        assert e["perm_id"] == 0

    def test_exception_in_callback_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        # Should not raise — callback catches all exceptions
        gw.execDetails(reqId=1, contract=SimpleNamespace(), execution=SimpleNamespace())


class TestExecDetailsEndCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.execDetailsEnd(reqId=42)
        e = _ev(q)
        assert e["type"] == "exec_details_end"
        assert e["req_id"] == 42

    def test_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.execDetailsEnd(reqId=1)


class TestCommissionReportCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        report = SimpleNamespace(
            execId="exec001",
            commission=Decimal("1.50"),
            currency="USD",
            realizedPNL=Decimal("25.00"),
        )
        gw.commissionReport(commissionReport=report)
        e = _ev(q)
        assert e["type"] == "commission_report"
        assert e["exec_id"] == "exec001"
        assert e["commission"] == 1.50
        assert e["realized_pnl"] == 25.00

    def test_handles_missing_attributes(self) -> None:
        gw, q = _make_gateway()
        report = SimpleNamespace()
        gw.commissionReport(commissionReport=report)
        e = _ev(q)
        assert e["exec_id"] == ""
        assert e["commission"] == 0.0

    def test_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.commissionReport(commissionReport=SimpleNamespace())


class TestContractDetailsCallback:
    def test_produces_event_with_details(self) -> None:
        gw, q = _make_gateway()
        inner_contract = SimpleNamespace(
            conId=12345,
            symbol="AAPL",
            secType="STK",
            exchange="SMART",
            primaryExchange="NASDAQ",
            currency="USD",
            localSymbol="AAPL",
            multiplier="",
        )
        details = SimpleNamespace(
            contract=inner_contract,
            contractMonth="",
            minTick=0.01,
            tradingHours="20240101:0930-20240101:1600",
            liquidHours="20240101:0930-20240101:1600",
            timeZoneId="US/Eastern",
        )
        gw.contractDetails(reqId=5, contractDetails=details)
        e = _ev(q)
        assert e["type"] == "contract_details"
        assert e["req_id"] == 5
        assert e["contract_details"]["symbol"] == "AAPL"
        assert e["contract_details"]["tradingHours"] == "20240101:0930-20240101:1600"
        assert e["contract_details"]["timeZoneId"] == "US/Eastern"

    def test_handles_no_contract_attribute(self) -> None:
        """When contractDetails lacks a contract attr, falls back to self."""
        gw, q = _make_gateway()
        details = SimpleNamespace(contractMonth="", minTick=0.01, tradingHours="", liquidHours="", timeZoneId="")
        gw.contractDetails(reqId=1, contractDetails=details)
        e = _ev(q)
        assert e["type"] == "contract_details"

    def test_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.contractDetails(reqId=1, contractDetails=SimpleNamespace())


class TestContractDetailsEndCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.contractDetailsEnd(reqId=99)
        e = _ev(q)
        assert e["type"] == "contract_details_end"
        assert e["req_id"] == 99

    def test_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.contractDetailsEnd(reqId=1)


class TestOpenOrderCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        contract = SimpleNamespace(conId=1, symbol="AAPL", secType="STK", exchange="SMART", currency="USD")
        order = SimpleNamespace(
            orderId=42, action="BUY", orderType="LMT", totalQuantity=Decimal("100"), lmtPrice=150.0, auxPrice=0.0
        )
        state = SimpleNamespace(status="Submitted", commission=Decimal("1.00"))
        gw.openOrder(orderId=42, contract=contract, order=order, orderState=state)
        e = _ev(q)
        assert e["type"] == "open_order"
        assert e["order"]["action"] == "BUY"
        assert e["order"]["totalQuantity"] == 100.0

    def test_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.openOrder(orderId=1, contract=SimpleNamespace(), order=SimpleNamespace(), orderState=SimpleNamespace())


class TestOpenOrderEndCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.openOrderEnd()
        assert _ev(q)["type"] == "open_order_end"


class TestPositionCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        contract = SimpleNamespace(conId=1, symbol="MSFT", secType="STK", exchange="SMART", currency="USD")
        gw.position(account="DU12345", contract=contract, pos=Decimal("200"), avgCost=310.50)
        e = _ev(q)
        assert e["type"] == "position"
        assert e["account"] == "DU12345"
        assert e["position"] == 200.0
        assert e["contract"]["symbol"] == "MSFT"

    def test_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.position(account="X", contract=SimpleNamespace(), pos=Decimal("0"), avgCost=0.0)


class TestPositionEndCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.positionEnd()
        assert _ev(q)["type"] == "position_end"


class TestHistoricalDataCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        bar = SimpleNamespace(
            date="20240101 10:00:00",
            open=100.0,
            high=105.0,
            low=99.0,
            close=103.0,
            volume=Decimal("50000"),
            wap=Decimal("102.5"),
            barCount=100,
        )
        gw.historicalData(reqId=7, bar=bar)
        e = _ev(q)
        assert e["type"] == "historical_data"
        assert e["bar"]["open"] == 100.0
        assert e["bar"]["volume"] == 50000.0

    def test_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.historicalData(
            reqId=1, bar=SimpleNamespace(date="x", open=0, high=0, low=0, close=0, volume=0, wap=0, barCount=0)
        )


class TestHistoricalDataEndCallback:
    def test_produces_event(self) -> None:
        gw, q = _make_gateway()
        gw.historicalDataEnd(reqId=7, start="20240101", end="20240201")
        e = _ev(q)
        assert e["type"] == "historical_data_end"
        assert e["start"] == "20240101"
        assert e["end"] == "20240201"


# ══════════════════════════════════════════════════════════════════════════════
# _push_event edge cases
# ══════════════════════════════════════════════════════════════════════════════


class TestPushEventEdgeCases:
    """Tests for _push_event validation guards."""

    def test_missing_type_key_drops_event(self, caplog: pytest.LogCaptureFixture) -> None:
        gw, q = _make_gateway()
        with caplog.at_level(logging.CRITICAL):
            gw._push_event({"timestamp": datetime.now()})
        assert not q.sync_q.put.called or all(
            call[0][0].get("type") is not None for call in q.sync_q.put.call_args_list
        )

    def test_missing_timestamp_key_drops_event(self, caplog: pytest.LogCaptureFixture) -> None:
        gw, q = _make_gateway()
        with caplog.at_level(logging.CRITICAL):
            gw._push_event({"type": "test"})
        # Event should not be pushed to queue
        assert q.sync_q.put.call_count == 0


class TestPushEventDebugValidation:
    """Tests for DEBUG-mode Pydantic validation branch in _push_event."""

    def test_debug_mode_validates_event(self) -> None:
        gw, q = _make_gateway(log_level="DEBUG")
        # Valid connected event passes through
        gw._push_event({"type": "connected", "timestamp": datetime.now()})
        assert q.sync_q.put.called

    def test_debug_mode_logs_validation_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        gw, q = _make_gateway(log_level="DEBUG")
        # ErrorEvent requires extra fields — push minimal event with type "error"
        # to trigger validation failure in DEBUG mode
        with caplog.at_level(logging.WARNING):
            gw._push_event(
                {
                    "type": "error",
                    "timestamp": datetime.now(),
                    # Missing required fields for ErrorEvent
                }
            )
        # Event still pushed despite validation warning
        assert q.sync_q.put.called

    def test_non_debug_mode_skips_validation(self) -> None:
        gw, q = _make_gateway(log_level="INFO")
        # Push an event with type "error" that would fail validation in DEBUG
        gw._push_event(
            {
                "type": "error",
                "timestamp": datetime.now(),
            }
        )
        assert q.sync_q.put.called

    def test_debug_mode_unknown_type_skips_validation(self) -> None:
        """Events with unknown types skip model validation but still push."""
        gw, q = _make_gateway(log_level="DEBUG")
        gw._push_event({"type": "unknown_type_for_test", "timestamp": datetime.now()})
        assert q.sync_q.put.called


# ══════════════════════════════════════════════════════════════════════════════
# error() callback — classification routing edge cases
# ══════════════════════════════════════════════════════════════════════════════


class TestErrorCallbackClassification:
    """Tests for the error() callback's classification and routing logic."""

    def test_known_transient_code_classified_correctly(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=162, errorString="Pacing violation")
        e = _ev(q)
        assert e["severity"] == "transient"
        assert e["error_policy"]["action"] == "retry"

    def test_known_fatal_code_classified_correctly(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=201, errorString="Order rejected")
        e = _ev(q)
        assert e["severity"] == "fatal"

    def test_known_informational_code(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=2106, errorString="HMDS data farm connected")
        e = _ev(q)
        assert e["severity"] == "informational"

    def test_unknown_code_below_2000_classified_fatal(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=999, errorString="Unknown error")
        e = _ev(q)
        assert e["severity"] == "fatal"
        assert e["error_policy"]["action"] == "raise"

    def test_unknown_code_at_or_above_2000_classified_informational(self) -> None:
        gw, q = _make_gateway()
        gw.error(reqId=1, errorTime=0, errorCode=2500, errorString="Farm info")
        e = _ev(q)
        assert e["severity"] == "informational"
        assert e["error_policy"]["action"] == "log"

    def test_fatal_global_error_triggers_reconnecting(self) -> None:
        """A fatal error with reqId=-1 while CONNECTED transitions to RECONNECTING."""
        gw, q = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=-1, errorTime=0, errorCode=326, errorString="Fatal socket")
        assert gw._connection_state == ConnectionState.RECONNECTING

    def test_fatal_global_halt_action_disconnects(self) -> None:
        """Code 10147 (halt action) should disconnect without reconnection."""
        gw, q = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=-1, errorTime=0, errorCode=10147, errorString="OrderId in use")
        assert gw._connection_state == ConnectionState.DISCONNECTED
        assert gw._intentional_disconnect is True

    def test_fatal_nonminus1_reqid_does_not_trigger_reconnection(self) -> None:
        """Fatal error with specific reqId doesn't trigger connection-level actions."""
        gw, q = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw.error(reqId=42, errorTime=0, errorCode=201, errorString="Order rejected")
        assert gw._connection_state == ConnectionState.CONNECTED

    def test_error_callback_exception_does_not_crash(self) -> None:
        gw, q = _make_gateway()
        q.sync_q.put.side_effect = RuntimeError("queue broken")
        gw.error(reqId=1, errorTime=0, errorCode=162, errorString="test")

    def test_advanced_order_reject_json_stored(self) -> None:
        gw, q = _make_gateway()
        gw.error(
            reqId=1, errorTime=0, errorCode=201, errorString="Rejected", advancedOrderRejectJson='{"reason": "test"}'
        )
        e = _ev(q)
        assert e["advanced_order_reject_json"] == '{"reason": "test"}'


# ══════════════════════════════════════════════════════════════════════════════
# Disconnect edge cases
# ══════════════════════════════════════════════════════════════════════════════


class TestDisconnectEdgeCases:
    def test_disconnect_already_disconnected_is_noop(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.DISCONNECTED
        asyncio.run(gw.disconnect())
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_cleanup_thread_handles_none_thread(self) -> None:
        gw, _ = _make_gateway()
        gw._msg_loop_thread = None
        gw._cleanup_thread()  # Should not raise

    def test_cleanup_thread_handles_dead_thread(self) -> None:
        gw, _ = _make_gateway()
        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = False
        gw._msg_loop_thread = mock_thread
        gw._cleanup_thread()
        mock_thread.join.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# Pydantic Event Model coverage
# ══════════════════════════════════════════════════════════════════════════════


class TestEventTypeToModelMapping:
    """Verify _EVENT_TYPE_TO_MODEL covers all KNOWN_EVENT_TYPES."""

    def test_all_known_types_have_model_mapping(self) -> None:
        """Every known event type should have a model in the dispatch map."""
        for event_type in KNOWN_EVENT_TYPES:
            assert event_type in _EVENT_TYPE_TO_MODEL, f"Missing model for {event_type}"

    def test_model_map_values_are_pydantic_models(self) -> None:
        from src.gateway.gateway import BaseGatewayEvent

        for event_type, model_cls in _EVENT_TYPE_TO_MODEL.items():
            assert issubclass(model_cls, BaseGatewayEvent), f"{event_type} maps to non-BaseGatewayEvent"


class TestConnectionStateEnum:
    def test_all_states(self) -> None:
        states = {s.value for s in ConnectionState}
        assert states == {"DISCONNECTED", "CONNECTING", "CONNECTED", "RECONNECTING"}
