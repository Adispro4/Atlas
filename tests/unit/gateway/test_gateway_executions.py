# Feature: boot-reconciliation
# Task 5.5: Unit tests for Layer 2 gateway extensions — execution events
"""Unit tests for execDetails, execDetailsEnd, commissionReport callbacks,
request_executions() outbound method, and Pydantic event models.

Tests use mocked ibapi — no live TWS connection required.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import (
    KNOWN_EVENT_TYPES,
    CommissionReportEvent,
    ConnectionState,
    ExecDetailsEndEvent,
    ExecDetailsEvent,
    IBKRGateway,
)


# ── Shared helpers ────────────────────────────────────────────────────────────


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
    """Get last pushed event from the mock janus sync_q."""
    mock_q.sync_q.put.assert_called()
    return mock_q.sync_q.put.call_args[0][0]


def _all_events(mock_q: MagicMock) -> list[dict[str, Any]]:
    """Get all pushed events from the mock janus sync_q."""
    return [call[0][0] for call in mock_q.sync_q.put.call_args_list]


def _mock_contract() -> SimpleNamespace:
    """Create a mock ibapi Contract object."""
    return SimpleNamespace(
        conId=12345,
        symbol="AAPL",
        secType="STK",
        exchange="SMART",
        currency="USD",
    )


def _mock_execution(  # noqa: PLR0913
    *,
    perm_id: int = 99,
    order_id: int = 42,
    exec_id: str = "0001",
    time: str = "20240615 14:30:00",
    acct_number: str = "DU12345",
    exchange: str = "ISLAND",
    side: str = "BOT",
    shares: float = 100.0,
    price: float = 150.50,
    avg_price: float = 150.50,
    cum_qty: float = 100.0,
) -> SimpleNamespace:
    """Create a mock ibapi Execution object."""
    return SimpleNamespace(
        permId=perm_id,
        orderId=order_id,
        execId=exec_id,
        time=time,
        acctNumber=acct_number,
        exchange=exchange,
        side=side,
        shares=shares,
        price=price,
        avgPrice=avg_price,
        cumQty=cum_qty,
    )


def _mock_commission_report(
    *,
    exec_id: str = "0001",
    commission: float = 1.50,
    currency: str = "USD",
    realized_pnl: float = 250.0,
) -> SimpleNamespace:
    """Create a mock ibapi CommissionReport object."""
    return SimpleNamespace(
        execId=exec_id,
        commission=commission,
        currency=currency,
        realizedPNL=realized_pnl,
    )


# ══════════════════════════════════════════════════════════════════════════════
# KNOWN_EVENT_TYPES inclusion
# ══════════════════════════════════════════════════════════════════════════════


class TestKnownEventTypesExecInclusion:
    """Verify the 3 new execution event types are in KNOWN_EVENT_TYPES."""

    def test_exec_details_in_known_types(self) -> None:
        assert "exec_details" in KNOWN_EVENT_TYPES

    def test_exec_details_end_in_known_types(self) -> None:
        assert "exec_details_end" in KNOWN_EVENT_TYPES

    def test_commission_report_in_known_types(self) -> None:
        assert "commission_report" in KNOWN_EVENT_TYPES

    def test_total_count_is_23(self) -> None:
        assert len(KNOWN_EVENT_TYPES) == 23


# ══════════════════════════════════════════════════════════════════════════════
# execDetails callback
# ══════════════════════════════════════════════════════════════════════════════


class TestExecDetailsCallback:
    """Tests for the execDetails EWrapper callback."""

    def test_produces_exec_details_event(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution())
        ev = _ev(q)
        assert ev["type"] == "exec_details"
        assert isinstance(ev["timestamp"], datetime)

    def test_extracts_perm_id(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution(perm_id=777))
        assert _ev(q)["perm_id"] == 777

    def test_extracts_order_id(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution(order_id=55))
        assert _ev(q)["order_id"] == 55

    def test_extracts_exec_id(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution(exec_id="E001"))
        assert _ev(q)["exec_id"] == "E001"

    def test_extracts_shares_as_float(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution(shares=50.0))
        assert _ev(q)["shares"] == 50.0
        assert isinstance(_ev(q)["shares"], float)

    def test_extracts_price(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution(price=155.25))
        assert _ev(q)["price"] == 155.25

    def test_extracts_side(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution(side="SLD"))
        assert _ev(q)["side"] == "SLD"

    def test_extracts_contract_dict(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=1, contract=_mock_contract(), execution=_mock_execution())
        cd = _ev(q)["contract"]
        assert cd["symbol"] == "AAPL"
        assert cd["secType"] == "STK"
        assert cd["exchange"] == "SMART"
        assert cd["currency"] == "USD"
        assert cd["conId"] == 12345

    def test_extracts_req_id(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(reqId=42, contract=_mock_contract(), execution=_mock_execution())
        assert _ev(q)["req_id"] == 42

    def test_extracts_avg_price_and_cum_qty(self) -> None:
        gw, q = _make_gateway()
        gw.execDetails(
            reqId=1,
            contract=_mock_contract(),
            execution=_mock_execution(avg_price=151.00, cum_qty=200.0),
        )
        ev = _ev(q)
        assert ev["avg_price"] == 151.00
        assert ev["cum_qty"] == 200.0


# ══════════════════════════════════════════════════════════════════════════════
# execDetailsEnd callback
# ══════════════════════════════════════════════════════════════════════════════


class TestExecDetailsEndCallback:
    """Tests for the execDetailsEnd EWrapper callback."""

    def test_produces_exec_details_end_event(self) -> None:
        gw, q = _make_gateway()
        gw.execDetailsEnd(reqId=7)
        ev = _ev(q)
        assert ev["type"] == "exec_details_end"
        assert isinstance(ev["timestamp"], datetime)

    def test_includes_req_id(self) -> None:
        gw, q = _make_gateway()
        gw.execDetailsEnd(reqId=99)
        assert _ev(q)["req_id"] == 99


# ══════════════════════════════════════════════════════════════════════════════
# commissionReport callback
# ══════════════════════════════════════════════════════════════════════════════


class TestCommissionReportCallback:
    """Tests for the commissionReport EWrapper callback."""

    def test_produces_commission_report_event(self) -> None:
        gw, q = _make_gateway()
        gw.commissionReport(commissionReport=_mock_commission_report())
        ev = _ev(q)
        assert ev["type"] == "commission_report"
        assert isinstance(ev["timestamp"], datetime)

    def test_extracts_exec_id(self) -> None:
        gw, q = _make_gateway()
        gw.commissionReport(commissionReport=_mock_commission_report(exec_id="E999"))
        assert _ev(q)["exec_id"] == "E999"

    def test_extracts_commission(self) -> None:
        gw, q = _make_gateway()
        gw.commissionReport(commissionReport=_mock_commission_report(commission=2.75))
        assert _ev(q)["commission"] == 2.75

    def test_extracts_currency(self) -> None:
        gw, q = _make_gateway()
        gw.commissionReport(commissionReport=_mock_commission_report(currency="EUR"))
        assert _ev(q)["currency"] == "EUR"

    def test_extracts_realized_pnl(self) -> None:
        gw, q = _make_gateway()
        gw.commissionReport(commissionReport=_mock_commission_report(realized_pnl=500.0))
        assert _ev(q)["realized_pnl"] == 500.0


# ══════════════════════════════════════════════════════════════════════════════
# request_executions() outbound method
# ══════════════════════════════════════════════════════════════════════════════


class TestRequestExecutions:
    """Tests for the request_executions() outbound method."""

    def test_calls_req_executions_when_connected(self) -> None:
        from unittest.mock import patch as mock_patch

        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        mock_filter = SimpleNamespace()

        with mock_patch("ibapi.client.EClient.reqExecutions") as mock_req:
            asyncio.run(gw.request_executions(req_id=123, exec_filter=mock_filter))
            mock_req.assert_called_once_with(gw, 123, mock_filter)

    def test_raises_when_not_connected(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.DISCONNECTED
        with pytest.raises(IBKRConnectionError, match="DISCONNECTED"):
            asyncio.run(gw.request_executions(req_id=1, exec_filter=SimpleNamespace()))

    def test_raises_when_kill_switch_active(self) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()
        with pytest.raises(IBKRConnectionError, match="kill switch"):
            asyncio.run(gw.request_executions(req_id=1, exec_filter=SimpleNamespace()))


# ══════════════════════════════════════════════════════════════════════════════
# Pydantic event model validation
# ══════════════════════════════════════════════════════════════════════════════


class TestExecDetailsPydanticModel:
    """Verify ExecDetailsEvent Pydantic model validates correctly."""

    def test_valid_event_accepted(self) -> None:
        ev = ExecDetailsEvent(
            type="exec_details",
            timestamp=datetime.now(),
            req_id=1,
            perm_id=99,
            order_id=42,
            exec_id="0001",
            time="20240615 14:30:00",
            account="DU12345",
            exchange="ISLAND",
            side="BOT",
            shares=100.0,
            price=150.50,
            avg_price=150.50,
            cum_qty=100.0,
            contract={"symbol": "AAPL"},
        )
        assert ev.perm_id == 99
        assert ev.shares == 100.0

    def test_missing_perm_id_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            ExecDetailsEvent(
                type="exec_details",
                timestamp=datetime.now(),
                req_id=1,
                # perm_id missing
                order_id=42,
                exec_id="0001",
                time="",
                account="",
                exchange="",
                side="",
                shares=0.0,
                price=0.0,
                avg_price=0.0,
                cum_qty=0.0,
                contract={},
            )


class TestExecDetailsEndPydanticModel:
    """Verify ExecDetailsEndEvent Pydantic model validates correctly."""

    def test_valid_event_accepted(self) -> None:
        ev = ExecDetailsEndEvent(
            type="exec_details_end",
            timestamp=datetime.now(),
            req_id=7,
        )
        assert ev.req_id == 7

    def test_missing_req_id_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            ExecDetailsEndEvent(
                type="exec_details_end",
                timestamp=datetime.now(),
                # req_id missing
            )


class TestCommissionReportPydanticModel:
    """Verify CommissionReportEvent Pydantic model validates correctly."""

    def test_valid_event_accepted(self) -> None:
        ev = CommissionReportEvent(
            type="commission_report",
            timestamp=datetime.now(),
            exec_id="E001",
            commission=1.50,
            currency="USD",
            realized_pnl=250.0,
        )
        assert ev.exec_id == "E001"
        assert ev.commission == 1.50

    def test_missing_exec_id_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            CommissionReportEvent(
                type="commission_report",
                timestamp=datetime.now(),
                # exec_id missing
                commission=0.0,
                currency="USD",
                realized_pnl=0.0,
            )


# ══════════════════════════════════════════════════════════════════════════════
# Consumer registration with new event types
# ══════════════════════════════════════════════════════════════════════════════


class TestConsumerRegistrationNewTypes:
    """Verify consumers can register for the new execution event types."""

    def test_register_for_exec_details(self) -> None:
        gw, _ = _make_gateway()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        gw.register_consumer(name="test_exec", queue=q, event_types=frozenset({"exec_details"}))
        assert "test_exec" in gw._consumers

    def test_register_for_all_three_exec_types(self) -> None:
        gw, _ = _make_gateway()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        gw.register_consumer(
            name="test_all_exec",
            queue=q,
            event_types=frozenset({"exec_details", "exec_details_end", "commission_report"}),
        )
        assert "test_all_exec" in gw._consumers
