"""Unit tests for src/gateway/gateway.py — core types and Pydantic event models.

Tests cover:
  - ConnectionState enum (4 members, correct string values)
  - KNOWN_EVENT_TYPES frozenset (20 members, specific event names)
  - RateLimiterProtocol (runtime-checkable)
  - _ConsumerEntry immutability
  - _SubscriptionRecord immutability
  - Each Pydantic event model: valid construction and strict-mode rejection

Validates: Requirements 7.8, 8.1, 4.4, 4.6 from Feature 4.1 spec.
"""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from src.gateway.gateway import (
    KNOWN_EVENT_TYPES,
    BaseGatewayEvent,
    ConnectionEvent,
    ConnectionState,
    ErrorEvent,
    FatalDisconnectEvent,
    HeartbeatTimeoutEvent,
    KillSwitchEvent,
    OpenOrderEvent,
    OrderStatusEvent,
    PositionEvent,
    RateLimiterProtocol,
    ReconnectionEvent,
    TickPriceEvent,
    TickSizeEvent,
    _ConsumerEntry,
    _SubscriptionRecord,
)


# ═══════════════════════════════════════════════════════════════════════════════
# ConnectionState Enum
# ═══════════════════════════════════════════════════════════════════════════════


class TestConnectionState:
    """Req 7.8: ConnectionState enum with exactly 4 members."""

    def test_has_exactly_4_members(self) -> None:
        assert len(ConnectionState) == 4

    def test_disconnected_value(self) -> None:
        assert ConnectionState.DISCONNECTED.value == "DISCONNECTED"

    def test_connecting_value(self) -> None:
        assert ConnectionState.CONNECTING.value == "CONNECTING"

    def test_connected_value(self) -> None:
        assert ConnectionState.CONNECTED.value == "CONNECTED"

    def test_reconnecting_value(self) -> None:
        assert ConnectionState.RECONNECTING.value == "RECONNECTING"

    def test_members_are_unique(self) -> None:
        values = [m.value for m in ConnectionState]
        assert len(values) == len(set(values))


# ═══════════════════════════════════════════════════════════════════════════════
# KNOWN_EVENT_TYPES
# ═══════════════════════════════════════════════════════════════════════════════


class TestKnownEventTypes:
    """Req 8.1: KNOWN_EVENT_TYPES is a closed frozenset of event type strings."""

    def test_is_frozenset(self) -> None:
        assert isinstance(KNOWN_EVENT_TYPES, frozenset)

    def test_has_23_members(self) -> None:
        """Design doc code block defines exactly 23 event type strings (20 original + 3 execution)."""
        assert len(KNOWN_EVENT_TYPES) == 23

    def test_all_members_are_strings(self) -> None:
        for t in KNOWN_EVENT_TYPES:
            assert isinstance(t, str), f"Non-string member: {t!r}"

    def test_connection_events_present(self) -> None:
        assert "connected" in KNOWN_EVENT_TYPES
        assert "connection_closed" in KNOWN_EVENT_TYPES
        assert "next_valid_id" in KNOWN_EVENT_TYPES

    def test_error_event_present(self) -> None:
        assert "error" in KNOWN_EVENT_TYPES

    def test_order_events_present(self) -> None:
        assert "order_status" in KNOWN_EVENT_TYPES
        assert "open_order" in KNOWN_EVENT_TYPES
        assert "open_order_end" in KNOWN_EVENT_TYPES

    def test_market_data_events_present(self) -> None:
        assert "tick_price" in KNOWN_EVENT_TYPES
        assert "tick_size" in KNOWN_EVENT_TYPES
        assert "historical_data" in KNOWN_EVENT_TYPES
        assert "historical_data_end" in KNOWN_EVENT_TYPES

    def test_position_events_present(self) -> None:
        assert "position" in KNOWN_EVENT_TYPES
        assert "position_end" in KNOWN_EVENT_TYPES

    def test_account_events_present(self) -> None:
        assert "current_time" in KNOWN_EVENT_TYPES

    def test_contract_events_present(self) -> None:
        assert "contract_details" in KNOWN_EVENT_TYPES
        assert "contract_details_end" in KNOWN_EVENT_TYPES

    def test_system_events_present(self) -> None:
        assert "heartbeat_timeout" in KNOWN_EVENT_TYPES
        assert "kill_switch_activated" in KNOWN_EVENT_TYPES
        assert "reconnection_complete" in KNOWN_EVENT_TYPES
        assert "tws_fatal_disconnect" in KNOWN_EVENT_TYPES

    def test_immutable(self) -> None:
        """frozenset cannot be mutated."""
        with pytest.raises(AttributeError):
            KNOWN_EVENT_TYPES.add("rogue_event")  # type: ignore[attr-defined]


# ═══════════════════════════════════════════════════════════════════════════════
# RateLimiterProtocol
# ═══════════════════════════════════════════════════════════════════════════════


class TestRateLimiterProtocol:
    """RateLimiterProtocol is a runtime-checkable Protocol."""

    def test_is_runtime_checkable(self) -> None:
        """A class with async acquire() satisfies the protocol via isinstance."""

        class _FakeLimiter:
            async def acquire(self) -> None:
                pass

        assert isinstance(_FakeLimiter(), RateLimiterProtocol)

    def test_class_without_acquire_does_not_satisfy(self) -> None:
        """A class missing acquire() is NOT a RateLimiterProtocol."""

        class _NoAcquire:
            pass

        assert not isinstance(_NoAcquire(), RateLimiterProtocol)


# ═══════════════════════════════════════════════════════════════════════════════
# _ConsumerEntry
# ═══════════════════════════════════════════════════════════════════════════════


class TestConsumerEntry:
    """_ConsumerEntry frozen dataclass immutability."""

    def test_construction(self) -> None:
        q: asyncio.Queue[dict] = asyncio.Queue(maxsize=100)
        entry = _ConsumerEntry(
            name="test_consumer",
            queue=q,
            event_types=frozenset({"tick_price", "tick_size"}),
        )
        assert entry.name == "test_consumer"
        assert entry.queue is q
        assert entry.event_types == frozenset({"tick_price", "tick_size"})

    def test_frozen_name_raises(self) -> None:
        entry = _ConsumerEntry(name="x", queue=asyncio.Queue(), event_types=frozenset())
        with pytest.raises(FrozenInstanceError):
            entry.name = "y"  # type: ignore[misc]

    def test_frozen_queue_raises(self) -> None:
        entry = _ConsumerEntry(name="x", queue=asyncio.Queue(), event_types=frozenset())
        with pytest.raises(FrozenInstanceError):
            entry.queue = asyncio.Queue()  # type: ignore[misc]

    def test_frozen_event_types_raises(self) -> None:
        entry = _ConsumerEntry(name="x", queue=asyncio.Queue(), event_types=frozenset())
        with pytest.raises(FrozenInstanceError):
            entry.event_types = frozenset({"error"})  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════════════════
# _SubscriptionRecord
# ═══════════════════════════════════════════════════════════════════════════════


class TestSubscriptionRecord:
    """_SubscriptionRecord frozen dataclass immutability."""

    def test_construction(self) -> None:
        mock_contract = MagicMock()
        record = _SubscriptionRecord(
            req_id=12345,
            contract=mock_contract,
            generic_tick_list="",
            snapshot=False,
            regulatory_snapshot=False,
        )
        assert record.req_id == 12345
        assert record.contract is mock_contract
        assert record.generic_tick_list == ""
        assert record.snapshot is False
        assert record.regulatory_snapshot is False

    def test_frozen_req_id_raises(self) -> None:
        record = _SubscriptionRecord(
            req_id=1, contract=MagicMock(), generic_tick_list="", snapshot=False, regulatory_snapshot=False
        )
        with pytest.raises(FrozenInstanceError):
            record.req_id = 2  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════════════════
# Pydantic Event Models — Valid Construction
# ═══════════════════════════════════════════════════════════════════════════════

_NOW = datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC)


class TestBaseGatewayEvent:
    """BaseGatewayEvent: type + timestamp required."""

    def test_valid_construction(self) -> None:
        event = BaseGatewayEvent(type="connected", timestamp=_NOW)
        assert event.type == "connected"
        assert event.timestamp == _NOW

    def test_missing_type_raises(self) -> None:
        with pytest.raises(ValidationError):
            BaseGatewayEvent(timestamp=_NOW)  # type: ignore[call-arg]

    def test_missing_timestamp_raises(self) -> None:
        with pytest.raises(ValidationError):
            BaseGatewayEvent(type="connected")  # type: ignore[call-arg]

    def test_strict_mode_rejects_string_timestamp(self) -> None:
        """strict=True rejects a plain string where datetime is expected."""
        with pytest.raises(ValidationError):
            BaseGatewayEvent(type="connected", timestamp="2025-01-15T12:00:00Z")  # type: ignore[arg-type]


class TestConnectionEvent:
    """ConnectionEvent: optional order_id for next_valid_id."""

    def test_connected_event(self) -> None:
        event = ConnectionEvent(type="connected", timestamp=_NOW)
        assert event.order_id is None

    def test_next_valid_id_event(self) -> None:
        event = ConnectionEvent(type="next_valid_id", timestamp=_NOW, order_id=42)
        assert event.order_id == 42


class TestErrorEvent:
    """ErrorEvent: full error classification fields."""

    def test_valid_construction(self) -> None:
        event = ErrorEvent(
            timestamp=_NOW,
            req_id=-1,
            error_code=502,
            error_string="Couldn't connect to TWS",
            error_time=1705305600,
            severity="fatal",
            error_policy={"action": "raise", "max_retries": 0},
        )
        assert event.type == "error"
        assert event.error_code == 502
        assert event.severity == "fatal"
        assert event.advanced_order_reject_json == ""

    def test_with_advanced_reject_json(self) -> None:
        event = ErrorEvent(
            timestamp=_NOW,
            req_id=100,
            error_code=201,
            error_string="Order rejected",
            error_time=1705305600,
            severity="fatal",
            error_policy={},
            advanced_order_reject_json='{"reason": "margin"}',
        )
        assert event.advanced_order_reject_json == '{"reason": "margin"}'


class TestTickPriceEvent:
    """TickPriceEvent: market data tick price."""

    def test_valid_construction(self) -> None:
        event = TickPriceEvent(
            timestamp=_NOW,
            req_id=10001,
            tick_type=4,
            price=150.25,
        )
        assert event.type == "tick_price"
        assert event.req_id == 10001
        assert event.price == 150.25
        assert event.attribs == {}

    def test_with_attribs(self) -> None:
        event = TickPriceEvent(
            timestamp=_NOW,
            req_id=10001,
            tick_type=4,
            price=150.25,
            attribs={"canAutoExecute": True, "pastLimit": False},
        )
        assert event.attribs["canAutoExecute"] is True


class TestTickSizeEvent:
    """TickSizeEvent: market data tick size (Decimal → float at boundary)."""

    def test_valid_construction(self) -> None:
        event = TickSizeEvent(
            timestamp=_NOW,
            req_id=10001,
            tick_type=5,
            size=200.0,
        )
        assert event.type == "tick_size"
        assert event.size == 200.0


class TestOrderStatusEvent:
    """OrderStatusEvent: full order lifecycle state."""

    def test_valid_construction(self) -> None:
        event = OrderStatusEvent(
            timestamp=_NOW,
            order_id=1001,
            status="Filled",
            filled=100.0,
            remaining=0.0,
            avg_fill_price=152.30,
            perm_id=987654321,
            parent_id=0,
            last_fill_price=152.30,
            client_id=2,
            why_held="",
        )
        assert event.type == "order_status"
        assert event.perm_id == 987654321
        assert event.mkt_cap_price == 0.0


class TestOpenOrderEvent:
    """OpenOrderEvent: order details with serialized contract/order/state."""

    def test_valid_construction(self) -> None:
        event = OpenOrderEvent(
            timestamp=_NOW,
            order_id=1001,
            contract={"symbol": "AAPL", "secType": "STK"},
            order={"action": "BUY", "totalQuantity": 100},
            order_state={"status": "Submitted"},
        )
        assert event.type == "open_order"
        assert event.contract["symbol"] == "AAPL"


class TestPositionEvent:
    """PositionEvent: account position data."""

    def test_valid_construction(self) -> None:
        event = PositionEvent(
            timestamp=_NOW,
            account="DU12345",
            contract={"symbol": "MSFT", "secType": "STK"},
            position=50.0,
            avg_cost=300.50,
        )
        assert event.type == "position"
        assert event.account == "DU12345"
        assert event.position == 50.0


class TestHeartbeatTimeoutEvent:
    """HeartbeatTimeoutEvent: dead-man's switch trigger."""

    def test_valid_construction(self) -> None:
        last_ts = datetime(2025, 1, 15, 11, 59, 50, tzinfo=UTC)
        event = HeartbeatTimeoutEvent(
            timestamp=_NOW,
            last_event_timestamp=last_ts,
            silence_duration_seconds=10.0,
        )
        assert event.type == "heartbeat_timeout"
        assert event.silence_duration_seconds == 10.0


class TestKillSwitchEvent:
    """KillSwitchEvent: emergency kill switch activation."""

    def test_valid_construction(self) -> None:
        event = KillSwitchEvent(
            timestamp=_NOW,
            source_thread="ibapi-msg-loop",
        )
        assert event.type == "kill_switch_activated"
        assert event.source_thread == "ibapi-msg-loop"


class TestReconnectionEvent:
    """ReconnectionEvent: successful reconnection with subscription replay count."""

    def test_valid_construction(self) -> None:
        event = ReconnectionEvent(
            timestamp=_NOW,
            resubscribed_count=5,
        )
        assert event.type == "reconnection_complete"
        assert event.resubscribed_count == 5


class TestFatalDisconnectEvent:
    """FatalDisconnectEvent: reconnection budget exhausted."""

    def test_valid_construction(self) -> None:
        event = FatalDisconnectEvent(
            timestamp=_NOW,
            budget_seconds=30.0,
            attempts=5,
        )
        assert event.type == "tws_fatal_disconnect"
        assert event.budget_seconds == 30.0
        assert event.attempts == 5


# ═══════════════════════════════════════════════════════════════════════════════
# Pydantic Event Models — Strict Mode Rejection
# ═══════════════════════════════════════════════════════════════════════════════


class TestStrictModeRejection:
    """strict=True on all event models rejects wrong types."""

    def test_error_event_rejects_string_error_code(self) -> None:
        with pytest.raises(ValidationError):
            ErrorEvent(
                timestamp=_NOW,
                req_id=-1,
                error_code="502",  # type: ignore[arg-type]
                error_string="msg",
                error_time=0,
                severity="fatal",
                error_policy={},
            )

    def test_tick_price_rejects_string_price(self) -> None:
        with pytest.raises(ValidationError):
            TickPriceEvent(
                timestamp=_NOW,
                req_id=1,
                tick_type=4,
                price="150.25",  # type: ignore[arg-type]
            )

    def test_order_status_rejects_string_filled(self) -> None:
        with pytest.raises(ValidationError):
            OrderStatusEvent(
                timestamp=_NOW,
                order_id=1,
                status="Filled",
                filled="100",  # type: ignore[arg-type]
                remaining=0.0,
                avg_fill_price=100.0,
                perm_id=1,
                parent_id=0,
                last_fill_price=100.0,
                client_id=1,
                why_held="",
            )

    def test_position_event_rejects_int_account(self) -> None:
        with pytest.raises(ValidationError):
            PositionEvent(
                timestamp=_NOW,
                account=12345,  # type: ignore[arg-type]
                contract={},
                position=50.0,
                avg_cost=300.0,
            )
