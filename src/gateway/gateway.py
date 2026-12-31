"""TWS Gateway -- connection lifecycle, janus bridge, event dispatch.

Core types, protocols, internal data classes, Pydantic event models, and
the IBKRGateway class (constructor, EWrapper callbacks, error routing,
connect/disconnect).

Dependency constraints (architecture.md §4):
  - src/gateway/ MUST NOT import from src/backtest/ or src/execution/.
  - Enforced via import-linter contract in pyproject.toml.

Thread boundary compliance (tech_constraints.md §2):
  - Inbound: janus_queue.sync_q.put() from EClient thread.
  - Outbound: direct EClient calls from asyncio thread.
  - Emergency: loop.call_soon_threadsafe() for kill switch only.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import enum
import logging
import re
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ibapi.client import EClient
from ibapi.wrapper import EWrapper

from src.core.const import MIN_SUPPORTED_SERVER_VERSION
from src.core.errors import IBKR_ERROR_POLICIES, IBKRConnectionError, WrongAccountError
from src.core.events import (
    AccountValueEvent,
    BaseGatewayEvent,
    CommissionReportEvent,
    ConnectionEvent,
    ContractDetailsEvent,
    CurrentTimeEvent,
    ErrorEvent,
    ExecDetailsEndEvent,
    ExecDetailsEvent,
    FatalDisconnectEvent,
    HeartbeatTimeoutEvent,
    HistoricalDataEndEvent,
    HistoricalDataEvent,
    KillSwitchEvent,
    MarketRuleEvent,
    OpenOrderEvent,
    OrderStatusEvent,
    PortfolioUpdateEvent,
    PositionEvent,
    ReconnectionEvent,
    TickPriceEvent,
    TickSizeEvent,
)


if TYPE_CHECKING:
    from ibapi.contract import Contract

    from src.core.context import LiveContext


logger = logging.getLogger(__name__)

__all__: list[str] = [
    "KNOWN_EVENT_TYPES",
    "BaseGatewayEvent",
    "CommissionReportEvent",
    "ConnectionEvent",
    "ConnectionState",
    "ContractDetailsEvent",
    "CurrentTimeEvent",
    "ErrorEvent",
    "ExecDetailsEndEvent",
    "ExecDetailsEvent",
    "FatalDisconnectEvent",
    "HeartbeatTimeoutEvent",
    "HistoricalDataEndEvent",
    "HistoricalDataEvent",
    "IBKRGateway",
    "KillSwitchEvent",
    "OpenOrderEvent",
    "OrderStatusEvent",
    "PositionEvent",
    "RateLimiterProtocol",
    "ReconnectionEvent",
    "TickPriceEvent",
    "TickSizeEvent",
]

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}
"""Logging domain tag for gateway operations."""

_ACCOUNT_VALUES = frozenset(
    {"NetLiquidation", "CashBalance", "AvailableFunds", "ExcessLiquidity", "InitMarginReq", "MaintMarginReq"}
)
"""The figures of ``updateAccountValue`` that Atlas uses. IBKR sends about a hundred."""

_PAPER_ACCOUNT_PREFIXES: tuple[str, ...] = ("DU", "DF")
"""IBKR paper account numbers start like this, real ones do not."""

_ORDER_MUTATING_METHODS: frozenset[str] = frozenset(
    {
        "cancel_order",
        "place_emergency_order",
        "place_order",
        "request_emergency_global_cancel",
        "request_global_cancel",
    }
)
"""Gateway methods that submit or cancel orders — blocked in dry_run mode.

All other gateway methods (market data, positions, contract details,
connection management) remain permitted in dry_run mode.

Feature 9.1 defense-in-depth: the primary gate is
``ExecutionManager.submit_signal()`` (Layer 3); this catches any code path
that bypasses ``submit_signal()`` (e.g. ``liquidate_all()`` during manual
lockfile kill switch activation).
"""


# ── Connection State Enum ─────────────────────────────────────────────────────


class ConnectionState(enum.Enum):
    """Gateway connection lifecycle states.

    Valid transitions (design.md §Architecture):
      DISCONNECTED -> CONNECTING  (connect)
      CONNECTING   -> CONNECTED   (nextValidId received)
      CONNECTING   -> DISCONNECTED (handshake timeout / failure)
      CONNECTED    -> RECONNECTING (unexpected connectionClosed / fatal global error)
      CONNECTED    -> DISCONNECTED (intentional disconnect)
      RECONNECTING -> CONNECTING  (retry attempt)
      RECONNECTING -> DISCONNECTED (budget exhausted / kill switch)
    """

    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"


# ── Rate Limiter Protocol ─────────────────────────────────────────────────────


@runtime_checkable
class RateLimiterProtocol(Protocol):
    """Protocol for the outbound message rate limiter (Feature 4.2).

    Any class implementing ``async def acquire(self) -> None`` satisfies
    this protocol.  The gateway calls ``await rate_limiter.acquire()``
    before every outbound EClient method call when a limiter is provided.
    """

    async def acquire(self) -> None: ...


# ── Known Event Types ─────────────────────────────────────────────────────────

KNOWN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        # Connection events
        "connected",
        "connection_closed",
        "next_valid_id",
        # Error events
        "error",
        # Order events
        "order_status",
        "open_order",
        "open_order_end",
        # Market data events
        "tick_price",
        "tick_size",
        "historical_data",
        "historical_data_end",
        # Position events
        "position",
        "position_end",
        # Account events
        "account_value",
        "current_time",
        "portfolio_update",
        # Contract events
        "contract_details",
        "contract_details_end",
        "market_rule",
        "historical_schedule",
        # System events
        "heartbeat_timeout",
        "kill_switch_activated",
        "reconnection_complete",
        "tws_fatal_disconnect",
        # Execution events (Feature 4.6 — boot reconciliation)
        "exec_details",
        "exec_details_end",
        "commission_report",
    }
)
"""Closed set of all event type strings pushed to the janus queue.

Property 9 (Event Dict Schema Consistency) guarantees that every event
dict pushed to janus has a ``"type"`` key whose value is a member of
this frozenset.  Consumers may only register for types in this set --
unknown types are rejected at registration time (Req 8.8).
"""


# ── Internal Data Classes ─────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class _ConsumerEntry:
    """Internal registry entry for a registered event consumer."""

    name: str
    queue: asyncio.Queue[dict[str, Any]]
    event_types: frozenset[str]


@dataclasses.dataclass(frozen=True)
class _SubscriptionRecord:
    """Stored metadata for market data replay after reconnection."""

    req_id: int
    contract: Contract
    generic_tick_list: str
    snapshot: bool
    regulatory_snapshot: bool


# ── Event Type → Pydantic Model Dispatch (DEBUG validation) ──────────────────

_EVENT_TYPE_TO_MODEL: dict[str, type[BaseGatewayEvent]] = {
    "connected": ConnectionEvent,
    "connection_closed": ConnectionEvent,
    "next_valid_id": ConnectionEvent,
    "error": ErrorEvent,
    "tick_price": TickPriceEvent,
    "tick_size": TickSizeEvent,
    "historical_data": HistoricalDataEvent,
    "historical_data_end": HistoricalDataEndEvent,
    "order_status": OrderStatusEvent,
    "open_order": OpenOrderEvent,
    "open_order_end": BaseGatewayEvent,
    "position": PositionEvent,
    "position_end": BaseGatewayEvent,
    "current_time": CurrentTimeEvent,
    "contract_details": ContractDetailsEvent,
    "contract_details_end": BaseGatewayEvent,
    "market_rule": MarketRuleEvent,
    "historical_schedule": BaseGatewayEvent,
    "heartbeat_timeout": HeartbeatTimeoutEvent,
    "kill_switch_activated": KillSwitchEvent,
    "reconnection_complete": ReconnectionEvent,
    "tws_fatal_disconnect": FatalDisconnectEvent,
    "exec_details": ExecDetailsEvent,
    "exec_details_end": ExecDetailsEndEvent,
    "commission_report": CommissionReportEvent,
    "portfolio_update": PortfolioUpdateEvent,
    "account_value": AccountValueEvent,
}


# ══════════════════════════════════════════════════════════════════════════════
# IBKRGateway -- Layer 2
# ══════════════════════════════════════════════════════════════════════════════


class IBKRGateway(EWrapper, EClient):  # type: ignore[misc]
    """TWS connection manager with janus bridge and asyncio dispatcher.

    Multiple-inheritance pattern (EWrapper + EClient) -- EXEMPT from
    depth-2 inheritance limit per contracts.md §1.
    """

    # ── 6.1: Constructor ──────────────────────────────────────────────────

    def __init__(
        self,
        context: LiveContext,
        *,
        rate_limiter: RateLimiterProtocol | None = None,
        consumer_queue_maxsize: int = 10_000,
        janus_depth_warning_threshold: int = 10_000,
    ) -> None:
        EWrapper.__init__(self)
        EClient.__init__(self, wrapper=self)

        self._context = context
        self._janus_queue = context.janus_queue
        self._config = context.config
        self._request_id_dispenser = context.request_id_dispenser
        self._rate_limiter = rate_limiter
        self._consumer_queue_maxsize = consumer_queue_maxsize
        self._janus_depth_warning_threshold = janus_depth_warning_threshold

        # Connection parameters derived from config
        ibkr = self._config.ibkr
        self._trading_mode: str = ibkr.trading_mode
        self._host: str = ibkr.host
        self._port: int = ibkr.port
        self._client_id: int = ibkr.active_client_id
        self._heartbeat_timeout_sec: int = ibkr.heartbeat_timeout_sec
        self._is_dry_run: bool = ibkr.trading_mode == "dry_run"

        # Internal state
        self._connection_state: ConnectionState = ConnectionState.DISCONNECTED
        self._consumers: dict[str, _ConsumerEntry] = {}
        self._subscriptions: dict[int, _SubscriptionRecord] = {}
        self._intentional_disconnect: bool = False
        self._kill_switch_event: asyncio.Event | None = None
        self._last_event_timestamp: datetime | None = None
        self._msg_loop_thread: threading.Thread | None = None
        self._handshake_event: asyncio.Event | None = None
        self._next_valid_order_id: int | None = None
        self._accounts: list[str] | None = None  # None until TWS has named them
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._ping_pending: bool = False

        logger.info(
            "IBKRGateway constructed: mode=%s host=%s port=%d client_id=%d",
            self._trading_mode,
            self._host,
            self._port,
            self._client_id,
            extra=_DOMAIN,
        )

    # ── Shared callback helpers ───────────────────────────────────────────

    @property
    def is_connected(self) -> bool:
        """Whether the gateway is currently in CONNECTED state.

        Public accessor for connection state checks — avoids external
        modules reaching into the private ``_connection_state`` attribute.
        """
        return self._connection_state == ConnectionState.CONNECTED

    @property
    def next_valid_order_id(self) -> int | None:
        """The most recent ``nextValidId`` received from TWS.

        Public read-only accessor — avoids external modules reaching
        into the private ``_next_valid_order_id`` attribute.
        """
        return self._next_valid_order_id

    def set_kill_switch_event(self, event: asyncio.Event) -> None:
        """Share the process-wide kill switch event, so it blocks orders here too."""
        self._kill_switch_event = event

    def _now_utc(self) -> datetime:
        """Return current UTC datetime (seam for test injection)."""
        return datetime.now(tz=UTC)

    def _update_last_event_timestamp(self) -> None:
        """Update the last-event timestamp for heartbeat tracking (Req 10.6)."""
        self._last_event_timestamp = self._now_utc()

    def _push_event(self, event: dict[str, Any]) -> None:
        """Push a structured event dict to janus sync_q.

        DN-3 lightweight assertion: every event must have "type" and "timestamp".
        Req 4.6: full Pydantic model_validate in DEBUG mode for schema drift detection.
        Called from the ibapi callback thread (Thread 2).
        """
        if "type" not in event:
            logger.critical("Event missing 'type' key: %s", sorted(event.keys()), extra=_DOMAIN)
            return
        if "timestamp" not in event:
            logger.critical("Event missing 'timestamp' key: %s", sorted(event.keys()), extra=_DOMAIN)
            return

        # Req 4.6: DEBUG-mode Pydantic validation to catch schema drift
        if self._config.logging.level == "DEBUG":
            model_cls = _EVENT_TYPE_TO_MODEL.get(event["type"])
            if model_cls is not None:
                try:
                    model_cls.model_validate(event)
                except Exception:
                    logger.warning(
                        "DEBUG schema validation failed for event type %r: %s",
                        event["type"],
                        event,
                        exc_info=True,
                        extra=_DOMAIN,
                    )

        self._janus_queue.sync_q.put(event)
        self._update_last_event_timestamp()

    # ── 6.2: EWrapper overrides -- connection and admin events ─────────────
    #
    # Scoped exception (tech_constraints.md §3 / §9): All EWrapper callback
    # overrides use `except Exception` to protect the ibapi message-loop
    # thread (Thread 2). An unhandled exception in any callback would crash
    # the entire message loop, killing all market data and order processing.
    # Each handler logs the full traceback at exception level — these are
    # thread-boundary safety catches, not error-swallowing.

    def connectAck(self, **kwargs: Any) -> None:  # noqa: N802, ARG002
        """TWS acknowledged connection. Push 'connected' event."""
        try:
            self._push_event({"type": "connected", "timestamp": self._now_utc()})
        except Exception:
            logger.exception("connectAck callback failed", extra=_DOMAIN)

    def nextValidId(self, orderId: int, **kwargs: Any) -> None:  # noqa: N802, N803, ARG002
        """Receive next valid order ID -- signals handshake completion."""
        try:
            self._next_valid_order_id = orderId
            self._push_event(
                {
                    "type": "next_valid_id",
                    "timestamp": self._now_utc(),
                    "order_id": orderId,
                }
            )
            if self._handshake_event is not None:
                self._handshake_event.set()
        except Exception:
            logger.exception("nextValidId callback failed", extra=_DOMAIN)

    def managedAccounts(self, accountsList: str, **kwargs: Any) -> None:  # noqa: N802, N803, ARG002
        """Accounts that TWS is logged in to. Sent once after each connection."""
        try:
            self._accounts = [account.strip() for account in accountsList.split(",") if account.strip()]
        except Exception:
            logger.exception("managedAccounts callback failed", extra=_DOMAIN)

    def connectionClosed(self, **kwargs: Any) -> None:  # noqa: N802, ARG002
        """TWS closed the connection."""
        try:
            self._push_event({"type": "connection_closed", "timestamp": self._now_utc()})
            if not self._intentional_disconnect and self._connection_state == ConnectionState.CONNECTED:
                self._connection_state = ConnectionState.RECONNECTING
                logger.warning(
                    "Unexpected connectionClosed -- transitioning to RECONNECTING",
                    extra=_DOMAIN,
                )
        except Exception:
            logger.exception("connectionClosed callback failed", extra=_DOMAIN)

    def currentTime(self, time_: int, **kwargs: Any) -> None:  # noqa: N802, ARG002
        """Server time response (heartbeat probe reply)."""
        try:
            self._ping_pending = False
            self._push_event(
                {
                    "type": "current_time",
                    "timestamp": self._now_utc(),
                    "server_time": time_,
                }
            )
        except Exception:
            logger.exception("currentTime callback failed", extra=_DOMAIN)

    # ── 6.3: EWrapper overrides -- market data and order events ────────────

    def tickPrice(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        tickType: int,  # noqa: N803
        price: float,
        attrib: Any,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Market data tick price callback."""
        try:
            attrib_dict: dict[str, bool] = {}
            if attrib is not None:
                for attr_name in ("canAutoExecute", "pastLimit", "preOpen"):
                    val = getattr(attrib, attr_name, None)
                    if val is not None:
                        attrib_dict[attr_name] = bool(val)
            self._push_event(
                {
                    "type": "tick_price",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "tick_type": tickType,
                    "price": price,
                    "attribs": attrib_dict,
                }
            )
        except Exception:
            logger.exception("tickPrice callback failed", extra=_DOMAIN)

    def tickSize(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        tickType: int,  # noqa: N803
        size: Any,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Market data tick size callback. Converts ibapi Decimal -> float."""
        try:
            self._push_event(
                {
                    "type": "tick_size",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "tick_type": tickType,
                    "size": float(size),
                }
            )
        except Exception:
            logger.exception("tickSize callback failed", extra=_DOMAIN)

    def historicalData(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        bar: Any,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Historical data bar callback."""
        try:
            self._push_event(
                {
                    "type": "historical_data",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "bar": {
                        "date": str(bar.date),
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": float(bar.volume),
                        "wap": float(bar.wap),
                        "bar_count": bar.barCount,
                    },
                }
            )
        except Exception:
            logger.exception("historicalData callback failed", extra=_DOMAIN)

    def historicalDataEnd(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        start: str,
        end: str,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Historical data end marker."""
        try:
            self._push_event(
                {
                    "type": "historical_data_end",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "start": start,
                    "end": end,
                }
            )
        except Exception:
            logger.exception("historicalDataEnd callback failed", extra=_DOMAIN)

    def historicalSchedule(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        startDateTime: str,  # noqa: N803, ARG002
        endDateTime: str,  # noqa: N803, ARG002
        timeZone: str,  # noqa: N803
        sessions: Any,
    ) -> None:
        """Past trading sessions, the answer to a historical request for ``SCHEDULE``."""
        try:
            self._push_event(
                {
                    "type": "historical_schedule",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "time_zone": timeZone,
                    "sessions": [
                        {"date": str(s.refDate), "start": str(s.startDateTime), "end": str(s.endDateTime)}
                        for s in sessions
                    ],
                }
            )
        except Exception:
            logger.exception("historicalSchedule callback failed", extra=_DOMAIN)

    def orderStatus(  # noqa: N802, PLR0913
        self,
        orderId: int,  # noqa: N803
        status: str,
        filled: Any,
        remaining: Any,
        avgFillPrice: float,  # noqa: N803
        permId: int,  # noqa: N803
        parentId: int,  # noqa: N803
        lastFillPrice: float,  # noqa: N803
        clientId: int,  # noqa: N803
        whyHeld: str,  # noqa: N803
        mktCapPrice: float = 0.0,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Order status callback. Converts ibapi Decimal fields -> float."""
        try:
            self._push_event(
                {
                    "type": "order_status",
                    "timestamp": self._now_utc(),
                    "order_id": orderId,
                    "status": status,
                    "filled": float(filled),
                    "remaining": float(remaining),
                    "avg_fill_price": avgFillPrice,
                    "perm_id": permId,
                    "parent_id": parentId,
                    "last_fill_price": lastFillPrice,
                    "client_id": clientId,
                    "why_held": whyHeld,
                    "mkt_cap_price": mktCapPrice,
                }
            )
        except Exception:
            logger.exception("orderStatus callback failed", extra=_DOMAIN)

    def openOrder(  # noqa: N802
        self,
        orderId: int,  # noqa: N803
        contract: Any,
        order: Any,
        orderState: Any,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Open order callback. Serializes contract/order/state to dicts."""
        try:
            contract_dict: dict[str, Any] = {
                "conId": getattr(contract, "conId", 0),
                "symbol": getattr(contract, "symbol", ""),
                "secType": getattr(contract, "secType", ""),
                "exchange": getattr(contract, "exchange", ""),
                "currency": getattr(contract, "currency", ""),
            }
            order_dict: dict[str, Any] = {
                "orderId": getattr(order, "orderId", 0),
                "action": getattr(order, "action", ""),
                "orderType": getattr(order, "orderType", ""),
                "totalQuantity": float(getattr(order, "totalQuantity", 0)),
                "lmtPrice": float(getattr(order, "lmtPrice", 0)),
                "auxPrice": float(getattr(order, "auxPrice", 0)),
            }
            state_dict: dict[str, Any] = {
                "status": getattr(orderState, "status", ""),
                "commission": float(getattr(orderState, "commission", 0)),
            }
            self._push_event(
                {
                    "type": "open_order",
                    "timestamp": self._now_utc(),
                    "order_id": orderId,
                    "contract": contract_dict,
                    "order": order_dict,
                    "order_state": state_dict,
                }
            )
        except Exception:
            logger.exception("openOrder callback failed", extra=_DOMAIN)

    def openOrderEnd(self, **kwargs: Any) -> None:  # noqa: N802, ARG002
        """End marker for open order data."""
        try:
            self._push_event({"type": "open_order_end", "timestamp": self._now_utc()})
        except Exception:
            logger.exception("openOrderEnd callback failed", extra=_DOMAIN)

    def position(
        self,
        account: str,
        contract: Any,
        pos: Any,
        avgCost: float,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Position callback. Converts ibapi Decimal position -> float."""
        try:
            contract_dict: dict[str, Any] = {
                "conId": getattr(contract, "conId", 0),
                "symbol": getattr(contract, "symbol", ""),
                "secType": getattr(contract, "secType", ""),
                "exchange": getattr(contract, "exchange", ""),
                "currency": getattr(contract, "currency", ""),
            }
            self._push_event(
                {
                    "type": "position",
                    "timestamp": self._now_utc(),
                    "account": account,
                    "contract": contract_dict,
                    "position": float(pos),
                    "avg_cost": avgCost,
                }
            )
        except Exception:
            logger.exception("position callback failed", extra=_DOMAIN)

    def positionEnd(self, **kwargs: Any) -> None:  # noqa: N802, ARG002
        """End marker for position data."""
        try:
            self._push_event({"type": "position_end", "timestamp": self._now_utc()})
        except Exception:
            logger.exception("positionEnd callback failed", extra=_DOMAIN)

    # ── 6.6: EWrapper overrides -- execution reports (Feature 4.6) ────────

    def updatePortfolio(  # noqa: N802 — ibapi signature
        self,
        contract: Any,
        position: Any,
        marketPrice: float,  # noqa: N803
        marketValue: float,  # noqa: N803, ARG002
        averageCost: float,  # noqa: N803, ARG002
        unrealizedPNL: float,  # noqa: N803, ARG002
        realizedPNL: float,  # noqa: N803, ARG002
        accountName: str,  # noqa: N803, ARG002
    ) -> None:
        """A held position and the broker's current price for it."""
        try:
            self._push_event(
                {
                    "type": "portfolio_update",
                    "timestamp": self._now_utc(),
                    "contract": {
                        "conId": contract.conId,
                        "symbol": contract.symbol,
                        "secType": contract.secType,
                        "currency": contract.currency,
                    },
                    "position": float(position),
                    "market_price": float(marketPrice),
                }
            )
        except Exception:
            logger.exception("updatePortfolio callback failed", extra=_DOMAIN)

    def updateAccountValue(  # noqa: N802
        self,
        key: str,
        val: str,
        currency: str,
        accountName: str,  # noqa: N803, ARG002
    ) -> None:
        """An account figure. The value, the margin and the cash of each currency are passed on.

        IBKR gives all but the cash in the account's base currency. The cash
        total over all currencies has the currency ``BASE`` and is left out.
        """
        if key not in _ACCOUNT_VALUES or currency in {"", "BASE"}:
            return
        try:
            self._push_event(
                {
                    "type": "account_value",
                    "timestamp": self._now_utc(),
                    "key": key,
                    "currency": currency,
                    "value": float(val),
                }
            )
        except Exception:
            logger.exception("updateAccountValue callback failed", extra=_DOMAIN)

    def execDetails(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        contract: Any,
        execution: Any,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Execution report callback — a fill has occurred."""
        try:
            contract_dict: dict[str, Any] = {
                "conId": getattr(contract, "conId", 0),
                "symbol": getattr(contract, "symbol", ""),
                "secType": getattr(contract, "secType", ""),
                "exchange": getattr(contract, "exchange", ""),
                "currency": getattr(contract, "currency", ""),
            }
            self._push_event(
                {
                    "type": "exec_details",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "perm_id": getattr(execution, "permId", 0),
                    "order_id": getattr(execution, "orderId", 0),
                    "client_id": getattr(execution, "clientId", -1),
                    "exec_id": getattr(execution, "execId", ""),
                    "time": getattr(execution, "time", ""),
                    "account": getattr(execution, "acctNumber", ""),
                    "exchange": getattr(execution, "exchange", ""),
                    "side": getattr(execution, "side", ""),
                    "shares": float(getattr(execution, "shares", 0)),
                    "price": float(getattr(execution, "price", 0)),
                    "avg_price": float(getattr(execution, "avgPrice", 0)),
                    "cum_qty": float(getattr(execution, "cumQty", 0)),
                    "contract": contract_dict,
                }
            )
        except Exception:
            logger.exception("execDetails callback failed", extra=_DOMAIN)

    def execDetailsEnd(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """End marker for execution report data."""
        try:
            self._push_event(
                {
                    "type": "exec_details_end",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                }
            )
        except Exception:
            logger.exception("execDetailsEnd callback failed", extra=_DOMAIN)

    def commissionAndFeesReport(  # noqa: N802
        self,
        commissionAndFeesReport: Any,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Commission callback under the name used by the vendored ``ibapi``."""
        self.commissionReport(commissionAndFeesReport)

    def commissionReport(  # noqa: N802
        self,
        commissionReport: Any,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Commission report callback — commission and realized PnL for a fill."""
        try:
            self._push_event(
                {
                    "type": "commission_report",
                    "timestamp": self._now_utc(),
                    "exec_id": getattr(commissionReport, "execId", ""),
                    "commission": float(
                        getattr(commissionReport, "commissionAndFees", getattr(commissionReport, "commission", 0))
                    ),
                    "currency": getattr(commissionReport, "currency", ""),
                    "realized_pnl": float(getattr(commissionReport, "realizedPNL", 0)),
                }
            )
        except Exception:
            logger.exception("commissionReport callback failed", extra=_DOMAIN)

    def contractDetails(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        contractDetails: Any,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Contract details callback.  Extracts structured fields for downstream consumers.

        Feature 4.3 (feed_manager) needs tradingHours/liquidHours/timeZoneId for RTH
        determination; Feature 4.6 (reconciliation) needs conId for matching.
        """
        try:
            # Extract the nested Contract object from ContractDetails
            contract = getattr(contractDetails, "contract", contractDetails)
            details_dict: dict[str, Any] = {
                # Core identification fields
                "conId": getattr(contract, "conId", 0),
                "symbol": getattr(contract, "symbol", ""),
                "secType": getattr(contract, "secType", ""),
                "exchange": getattr(contract, "exchange", ""),
                "primaryExchange": getattr(contract, "primaryExchange", ""),
                "currency": getattr(contract, "currency", ""),
                # Contract specifics
                "localSymbol": getattr(contract, "localSymbol", ""),
                "contractMonth": getattr(contractDetails, "contractMonth", ""),
                "minTick": getattr(contractDetails, "minTick", 0.0),
                "priceMagnifier": getattr(contractDetails, "priceMagnifier", 0),
                # Exchanges and the market rule of each, in the same order
                "validExchanges": getattr(contractDetails, "validExchanges", ""),
                "marketRuleIds": getattr(contractDetails, "marketRuleIds", ""),
                "multiplier": getattr(contract, "multiplier", ""),
                # Trading schedule fields (consumed by Feature 4.3 for RTH)
                "tradingHours": getattr(contractDetails, "tradingHours", ""),
                "liquidHours": getattr(contractDetails, "liquidHours", ""),
                "timeZoneId": getattr(contractDetails, "timeZoneId", ""),
            }
            self._push_event(
                {
                    "type": "contract_details",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "contract_details": details_dict,
                }
            )
        except Exception:
            logger.exception("contractDetails callback failed", extra=_DOMAIN)

    def contractDetailsEnd(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """End marker for contract details data."""
        try:
            self._push_event(
                {
                    "type": "contract_details_end",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                }
            )
        except Exception:
            logger.exception("contractDetailsEnd callback failed", extra=_DOMAIN)

    def marketRule(self, marketRuleId: int, priceIncrements: Any) -> None:  # noqa: N802, N803
        """The price steps of a market rule."""
        try:
            self._push_event(
                {
                    "type": "market_rule",
                    "timestamp": self._now_utc(),
                    "market_rule_id": marketRuleId,
                    "steps": [(float(step.lowEdge), float(step.increment)) for step in priceIncrements],
                }
            )
        except Exception:
            logger.exception("marketRule callback failed", extra=_DOMAIN)

    # ── 6.4: error() callback with IBKR error classification ─────────────

    def error(
        self,
        reqId: int = -1,  # noqa: N803
        errorTime: int = 0,  # noqa: N803
        errorCode: int = 0,  # noqa: N803
        errorString: str = "",  # noqa: N803
        advancedOrderRejectJson: str = "",  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """IBKR error callback with classification routing.

        Classifies via IBKR_ERROR_POLICIES with fallback:
          code < 2000 -> fatal, code >= 2000 -> informational (Req 9.4).
        """
        try:
            policy = IBKR_ERROR_POLICIES.get(errorCode)
            if policy is not None:
                severity = policy.severity
                policy_dict = dataclasses.asdict(policy)
            else:
                severity = "fatal" if errorCode < 2000 else "informational"  # noqa: PLR2004
                policy_dict = {
                    "severity": severity,
                    "max_retries": 0,
                    "backoff_seconds": 0.0,
                    "action": "raise" if severity == "fatal" else "log",
                    "alert_level": "CRITICAL" if severity == "fatal" else "INFO",
                }

            log_fn = logger.error if severity == "fatal" else logger.warning if severity == "transient" else logger.info
            log_fn(
                "IBKR error: reqId=%d code=%d severity=%s msg=%r",
                reqId,
                errorCode,
                severity,
                errorString,
                extra=_DOMAIN,
            )

            self._push_event(
                {
                    "type": "error",
                    "timestamp": self._now_utc(),
                    "req_id": reqId,
                    "error_code": errorCode,
                    "error_string": errorString,
                    "error_time": errorTime,
                    "severity": severity,
                    "error_policy": policy_dict,
                    "advanced_order_reject_json": advancedOrderRejectJson,
                }
            )

            # Fatal global errors with reqId == -1 while CONNECTED (Req 9.5)
            if severity == "fatal" and reqId == -1 and self._connection_state == ConnectionState.CONNECTED:
                action = policy_dict.get("action", "raise")
                if action == "halt":
                    logger.critical(
                        "Fatal error %d with action=halt -- disconnecting without reconnection",
                        errorCode,
                        extra=_DOMAIN,
                    )
                    self._intentional_disconnect = True
                    self._connection_state = ConnectionState.DISCONNECTED
                else:
                    logger.warning(
                        "Fatal global error %d -- triggering reconnection",
                        errorCode,
                        extra=_DOMAIN,
                    )
                    self._connection_state = ConnectionState.RECONNECTING

        except Exception:
            logger.exception("error callback failed", extra=_DOMAIN)

    # ── 6.8: connect() ───────────────────────────────────────────────────

    async def connect(self) -> None:
        """Connect to TWS/IB Gateway. Blocks until handshake completes.

        Raises
        ------
        IBKRConnectionError
            On socket failure, handshake timeout, server version mismatch,
            or if not in DISCONNECTED state (EC-12).
        """
        if self._connection_state != ConnectionState.DISCONNECTED:
            msg = f"Cannot connect: current state is {self._connection_state.value} (must be DISCONNECTED)"
            raise IBKRConnectionError(message=msg)

        self._connection_state = ConnectionState.CONNECTING
        self._intentional_disconnect = False
        self._handshake_event = asyncio.Event()
        self._accounts = None

        logger.info(
            "Connecting to %s:%d (client_id=%d, mode=%s)",
            self._host,
            self._port,
            self._client_id,
            self._trading_mode,
            extra=_DOMAIN,
        )

        try:
            # Blocking TCP handshake -- ONLY permitted asyncio.to_thread in gateway
            await asyncio.to_thread(EClient.connect, self, self._host, self._port, self._client_id)

            if not self.isConnected():
                msg = (
                    f"Connection to {self._host}:{self._port} failed "
                    f"(TWS/IB Gateway not reachable or client_id "
                    f"{self._client_id} already in use)"
                )
                raise IBKRConnectionError(message=msg)

            # Start ibapi message loop thread
            self._msg_loop_thread = threading.Thread(
                target=self.run,
                name="ibapi-msg-loop",
                daemon=True,
            )
            self._msg_loop_thread.start()

            # Wait for nextValidId (handshake completion)
            try:
                await asyncio.wait_for(
                    self._handshake_event.wait(),
                    timeout=self._heartbeat_timeout_sec,
                )
            except TimeoutError:
                msg = f"Handshake timeout after {self._heartbeat_timeout_sec}s -- nextValidId not received"
                raise IBKRConnectionError(message=msg) from None

            # Check server version (EC-10)
            sv = self.serverVersion()
            if sv is not None and sv < MIN_SUPPORTED_SERVER_VERSION:
                logger.critical(
                    "Server version %d below minimum %d -- disconnecting",
                    sv,
                    MIN_SUPPORTED_SERVER_VERSION,
                    extra=_DOMAIN,
                )
                await self.disconnect()
                msg = f"Server version {sv} below minimum {MIN_SUPPORTED_SERVER_VERSION}"
                raise IBKRConnectionError(message=msg)

            await self._check_account()

            self._connection_state = ConnectionState.CONNECTED
            logger.info(
                "Connected. Server version: %s, next_valid_order_id: %s",
                sv,
                self._next_valid_order_id,
                extra=_DOMAIN,
            )

            # Start heartbeat monitor (Req 10.1-10.8)
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        except WrongAccountError:
            await self.disconnect()
            raise
        except IBKRConnectionError:
            self._connection_state = ConnectionState.DISCONNECTED
            self._cleanup_thread()
            raise
        except Exception as exc:
            self._connection_state = ConnectionState.DISCONNECTED
            self._cleanup_thread()
            raise IBKRConnectionError(
                message=f"Connection failed: {exc}",
                original_error=exc,
            ) from exc

    async def _check_account(self) -> None:
        """Refuse a connection whose account does not fit the trading mode.

        The port alone does not say whether TWS trades real money. Runs before
        the state becomes CONNECTED, so nothing can be sent before it passes,
        also after a reconnection. A dry run sends no orders and may use either.
        """
        if self._is_dry_run:
            return
        deadline = time.monotonic() + self._heartbeat_timeout_sec
        while self._accounts is None and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

        accounts = self._accounts
        if not accounts:
            raise IBKRConnectionError(message="TWS did not say which account it is logged in to")
        if self._trading_mode == "paper" and not all(a.startswith(_PAPER_ACCOUNT_PREFIXES) for a in accounts):
            problem = "Atlas runs in paper mode, but TWS is logged in to a live account"
        elif self._trading_mode == "live" and any(a.startswith(_PAPER_ACCOUNT_PREFIXES) for a in accounts):
            problem = "Atlas runs in live mode, but TWS is logged in to a paper account"
        else:
            return
        msg = f"{problem} (port {self._port}). No orders are sent. Check the port and the login."
        logger.critical(msg, extra=_DOMAIN)
        raise WrongAccountError(message=msg)

    def _cleanup_thread(self) -> None:
        """Join the ibapi message loop thread with a 5s timeout."""
        if self._msg_loop_thread is not None and self._msg_loop_thread.is_alive():
            self._msg_loop_thread.join(timeout=5.0)
            if self._msg_loop_thread.is_alive():
                logger.warning(
                    "ibapi-msg-loop thread did not terminate within 5s",
                    extra=_DOMAIN,
                )
        self._msg_loop_thread = None

    # ── 6.9: disconnect() and async context manager ──────────────────────

    async def disconnect(self) -> None:
        """Graceful disconnect. Safe to call multiple times (Req 12.7)."""
        if self._connection_state == ConnectionState.DISCONNECTED:
            return

        logger.info(
            "Disconnecting (state=%s)",
            self._connection_state.value,
            extra=_DOMAIN,
        )

        # 1. Suppress reconnection (Req 12.1)
        self._intentional_disconnect = True

        # 2. Cancel heartbeat task (Req 10.8, 12.8)
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None

        # 3. Close TCP socket (Req 12.2)
        try:
            EClient.disconnect(self)
        except Exception:
            logger.exception("EClient.disconnect() raised", extra=_DOMAIN)

        # 4. Join thread (Req 12.3)
        self._cleanup_thread()

        # 5. Drain janus async queue (Req 12.4, 2s max)
        drain_deadline = time.monotonic() + 2.0
        drained = 0
        while time.monotonic() < drain_deadline:
            try:
                self._janus_queue.async_q.get_nowait()
                drained += 1
            except asyncio.QueueEmpty:
                break
        if drained > 0:
            logger.debug("Drained %d events from janus async queue", drained, extra=_DOMAIN)

        # 6. Reset state (Req 12.5)
        self._consumers.clear()
        self._subscriptions.clear()
        self._connection_state = ConnectionState.DISCONNECTED
        self._next_valid_order_id = None
        self._last_event_timestamp = None
        self._ping_pending = False
        self._handshake_event = None

        logger.info("Disconnected", extra=_DOMAIN)

    async def shutdown(self) -> None:
        """Full shutdown. Alias for disconnect() -- Feature 5.5 extends."""
        await self.disconnect()

    async def __aenter__(self) -> IBKRGateway:
        """Async context manager entry: connect and return self."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> bool:
        """Async context manager exit: disconnect, never suppress exceptions."""
        await self.disconnect()
        return False

    # ══════════════════════════════════════════════════════════════════════
    # Layer 3 -- Async orchestration
    # ══════════════════════════════════════════════════════════════════════

    # ── 9.1: Dispatcher and consumer registration ─────────────────────────

    _CONSUMER_NAME_RE: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

    def register_consumer(
        self,
        name: str,
        queue: asyncio.Queue[dict[str, Any]],
        event_types: frozenset[str],
    ) -> None:
        """Register a consumer for specific event types (Req 8.1, 8.6, 8.8)."""
        if not self._CONSUMER_NAME_RE.fullmatch(name):
            msg = f"Invalid consumer name {name!r}: must match {self._CONSUMER_NAME_RE.pattern} (1-64 chars)"
            raise ValueError(msg)

        if name in self._consumers:
            msg = f"Consumer {name!r} already registered"
            raise ValueError(msg)

        unknown = event_types - KNOWN_EVENT_TYPES
        if unknown:
            msg = f"Unknown event types: {sorted(unknown)}"
            raise ValueError(msg)

        self._consumers[name] = _ConsumerEntry(
            name=name,
            queue=queue,
            event_types=event_types,
        )
        logger.info(
            "Consumer registered: %s (types=%s)",
            name,
            sorted(event_types),
            extra=_DOMAIN,
        )

    def deregister_consumer(self, name: str) -> None:
        """Remove a consumer. No-op if not registered (Req 8.4)."""
        removed = self._consumers.pop(name, None)
        if removed is not None:
            logger.info("Consumer deregistered: %s", name, extra=_DOMAIN)

    async def run_dispatcher(self) -> None:  # noqa: PLR0912
        """Main dispatch loop (Req 8.2, 8.3, 8.5, DN-1).

        Consumes from janus async_q and fans out to registered consumers.
        Runs as a long-lived asyncio task.  Also monitors connection state
        to trigger the reconnection loop when the state transitions to
        RECONNECTING (set by connectionClosed or error callbacks on the
        ibapi thread).
        """
        depth_check_interval = 10.0
        last_depth_check = time.monotonic()
        reconnection_task: asyncio.Task[None] | None = None

        logger.info("Dispatcher started", extra=_DOMAIN)
        try:
            while True:
                # Periodic janus depth check (DN-1)
                now_mono = time.monotonic()
                if now_mono - last_depth_check >= depth_check_interval:
                    last_depth_check = now_mono
                    try:
                        depth = self._janus_queue.sync_q.qsize()
                    except Exception:
                        depth = 0  # Queue may be in transition during reconnection
                    if isinstance(depth, int) and depth > self._janus_depth_warning_threshold:
                        logger.warning(
                            "Janus queue depth %d exceeds threshold %d",
                            depth,
                            self._janus_depth_warning_threshold,
                            extra=_DOMAIN,
                        )

                # Auto-trigger reconnection when ibapi callbacks set RECONNECTING
                if self._connection_state == ConnectionState.RECONNECTING and (
                    reconnection_task is None or reconnection_task.done()
                ):
                    logger.info("Dispatcher detected RECONNECTING state -- launching reconnection loop", extra=_DOMAIN)
                    reconnection_task = asyncio.create_task(self._reconnection_loop())

                try:
                    event: dict[str, Any] = await asyncio.wait_for(
                        self._janus_queue.async_q.get(),
                        timeout=1.0,
                    )
                except TimeoutError:
                    continue
                except Exception:
                    # janus 2.0 raises QueueShutDown when the queue is closed
                    # or the underlying Python queue shuts down.  This can
                    # happen during forced disconnections (EClient.disconnect)
                    # when the ibapi thread dies and queue cleanup propagates.
                    #
                    # If the gateway is in an intentional disconnect, this is
                    # expected — the dispatcher should exit its loop cleanly.
                    if self._intentional_disconnect:
                        logger.debug("Janus queue shut down during intentional disconnect", extra=_DOMAIN)
                        return
                    # Otherwise, continue the loop.  The reconnection detector
                    # at the top will launch _reconnection_loop() if needed.
                    # The new ibapi thread from _attempt_reconnect() will push
                    # events to the same janus queue once reconnected.
                    logger.debug(
                        "Janus queue error in dispatcher (state=%s) — continuing",
                        self._connection_state.value,
                        extra=_DOMAIN,
                    )
                    await asyncio.sleep(0.5)
                    continue

                event_type = event.get("type", "")

                # Fan-out to matching consumers (Req 8.3)
                for entry in list(self._consumers.values()):
                    if event_type not in entry.event_types:
                        continue
                    try:
                        entry.queue.put_nowait(event)
                    except asyncio.QueueFull:
                        logger.warning(
                            "Consumer %s queue full (size=%d), dropping %s event",
                            entry.name,
                            entry.queue.maxsize,
                            event_type,
                            extra=_DOMAIN,
                        )

        except asyncio.CancelledError:
            logger.info("Dispatcher cancelled", extra=_DOMAIN)
        except Exception:
            logger.exception("Dispatcher crashed", extra=_DOMAIN)

    # ── 9.5: Outbound call wrappers ──────────────────────────────────────

    def _check_outbound_preconditions(self, method_name: str) -> None:
        """Shared guard for all outbound calls (Req 5.4, 11.3).

        Check order: connection state → dry run gate → kill switch.
        """
        if self._connection_state != ConnectionState.CONNECTED:
            msg = f"Cannot call {method_name}: state is {self._connection_state.value} (must be CONNECTED)"
            raise IBKRConnectionError(message=msg)

        # Dry run defense-in-depth: block order-mutating methods even if
        # connected.  Non-order methods (market data, positions) allowed.
        if self._is_dry_run and method_name in _ORDER_MUTATING_METHODS:
            with contextlib.suppress(Exception):
                logger.warning(
                    "Dry run: blocked %s — order-mutating method prohibited in dry_run mode",
                    method_name,
                    extra=_DOMAIN,
                )
            msg = f"Cannot call {method_name}: order-mutating methods are blocked in dry_run mode"
            raise IBKRConnectionError(message=msg)

        if self._kill_switch_event is not None and self._kill_switch_event.is_set():
            msg = f"Cannot call {method_name}: kill switch is active"
            raise IBKRConnectionError(message=msg)

    async def _acquire_rate_limit(self) -> None:
        """Await rate limiter if configured (Req 5.3)."""
        if self._rate_limiter is not None:
            await self._rate_limiter.acquire()

    async def place_order(
        self,
        order_id: int,
        contract: Any,
        order: Any,
    ) -> None:
        """Submit an order via EClient.placeOrder() (Req 5.5)."""
        self._check_outbound_preconditions("place_order")
        await self._acquire_rate_limit()

        logger.info(
            "Placing order: order_id=%d symbol=%s action=%s type=%s",
            order_id,
            getattr(contract, "symbol", "?"),
            getattr(order, "action", "?"),
            getattr(order, "orderType", "?"),
            extra=_DOMAIN,
        )
        EClient.placeOrder(self, order_id, contract, order)

    async def cancel_order(
        self,
        order_id: int,
        order_cancel: Any = None,
    ) -> None:
        """Cancel an order via EClient.cancelOrder()."""
        self._check_outbound_preconditions("cancel_order")
        await self._acquire_rate_limit()

        if order_cancel is None:
            from ibapi.order_cancel import OrderCancel

            order_cancel = OrderCancel()
        EClient.cancelOrder(self, order_id, order_cancel)

    async def request_market_data(
        self,
        req_id: int,
        contract: Any,
        generic_tick_list: str = "",
        snapshot: bool = False,
        regulatory_snapshot: bool = False,
    ) -> None:
        """Subscribe to market data. Stores subscription for reconnection replay (Req 7.4, 7.6)."""
        self._check_outbound_preconditions("request_market_data")
        await self._acquire_rate_limit()

        self._subscriptions[req_id] = _SubscriptionRecord(
            req_id=req_id,
            contract=contract,
            generic_tick_list=generic_tick_list,
            snapshot=snapshot,
            regulatory_snapshot=regulatory_snapshot,
        )
        EClient.reqMktData(
            self,
            req_id,
            contract,
            generic_tick_list,
            snapshot,
            regulatory_snapshot,
            [],
        )

    async def cancel_market_data(self, req_id: int) -> None:
        """Cancel market data subscription (Req 5.1)."""
        self._check_outbound_preconditions("cancel_market_data")
        await self._acquire_rate_limit()

        self._subscriptions.pop(req_id, None)
        EClient.cancelMktData(self, req_id)

    async def request_positions(self) -> None:
        """Request all positions via EClient.reqPositions()."""
        self._check_outbound_preconditions("request_positions")
        await self._acquire_rate_limit()
        EClient.reqPositions(self)

    async def request_account_updates(self) -> None:
        """Subscribe to position prices and account values.

        TWS sends them when a position changes and otherwise about every three
        minutes, without a market data subscription. They stop when the
        connection drops, so ask again after each reconnection.
        """
        self._check_outbound_preconditions("request_account_updates")
        await self._acquire_rate_limit()
        EClient.reqAccountUpdates(self, True, "")

    async def request_open_orders(self) -> None:
        """Request all open orders via EClient.reqAllOpenOrders()."""
        self._check_outbound_preconditions("request_open_orders")
        await self._acquire_rate_limit()
        EClient.reqAllOpenOrders(self)

    async def request_executions(self, req_id: int, exec_filter: Any) -> None:
        """Request execution reports via EClient.reqExecutions().

        Parameters
        ----------
        req_id : int
            Request ID from the ``RequestIdDispenser``.
        exec_filter : ExecutionFilter
            ibapi ``ExecutionFilter`` object specifying time range and
            other criteria for the execution report query.
        """
        self._check_outbound_preconditions("request_executions")
        await self._acquire_rate_limit()
        EClient.reqExecutions(self, req_id, exec_filter)

    async def request_current_time(self) -> None:
        """Request server time via EClient.reqCurrentTime()."""
        self._check_outbound_preconditions("request_current_time")
        await self._acquire_rate_limit()
        EClient.reqCurrentTime(self)

    async def request_global_cancel(self) -> None:
        """Cancel all orders via EClient.reqGlobalCancel()."""
        self._check_outbound_preconditions("request_global_cancel")
        await self._acquire_rate_limit()

        from ibapi.order_cancel import OrderCancel

        EClient.reqGlobalCancel(self, OrderCancel())

    # ── 9.5b: Emergency outbound wrappers (Feature 4.4 pre-task) ────────

    def _check_emergency_preconditions(self, method_name: str) -> None:
        """Guard for emergency outbound calls — skips kill switch check.

        Identical to ``_check_outbound_preconditions()`` except the
        ``kill_switch_event.is_set()`` guard is intentionally omitted.
        Emergency liquidation orders (kill switch path) MUST reach the
        broker even while the kill switch flag is active.

        In dry_run mode, order-mutating methods are blocked even for
        emergency calls since no real positions exist to liquidate.
        Defense-in-depth: even emergency methods are blocked in dry run.

        Only checks connection state and dry run gate: raises
        ``IBKRConnectionError`` if the gateway is not in ``CONNECTED``
        state or if order-mutating in dry_run mode.

        See ``tech_constraints.md`` §2 scoped exception and
        ``execution_live.md`` §5 for the tiered emergency collar design.
        """
        if self._connection_state != ConnectionState.CONNECTED:
            msg = f"Cannot call {method_name}: state is {self._connection_state.value} (must be CONNECTED)"
            raise IBKRConnectionError(message=msg)

        if self._is_dry_run and method_name in _ORDER_MUTATING_METHODS:
            with contextlib.suppress(Exception):
                logger.warning(
                    "Dry run: blocked %s — order-mutating method prohibited in dry_run mode",
                    method_name,
                    extra=_DOMAIN,
                )
            msg = f"Cannot call {method_name}: order-mutating methods are blocked in dry_run mode"
            raise IBKRConnectionError(message=msg)

    async def place_emergency_order(
        self,
        order_id: int,
        contract: Any,
        order: Any,
    ) -> None:
        """Submit an emergency liquidation order — bypasses kill switch guard.

        Identical to ``place_order()`` except it calls
        ``_check_emergency_preconditions()`` (no kill switch check).
        Still acquires a rate limiter token.  Logs at CRITICAL instead
        of INFO to distinguish emergency traffic in the audit trail.

        Used exclusively by ``ExecutionManager.liquidate_all()`` during
        kill switch activation (Feature 5.4).

        Requirements: 10.3, 10.4, 10.9 (execution_live.md §5).
        """
        self._check_emergency_preconditions("place_emergency_order")
        await self._acquire_rate_limit()

        logger.critical(
            "EMERGENCY order: order_id=%d symbol=%s action=%s type=%s",
            order_id,
            getattr(contract, "symbol", "?"),
            getattr(order, "action", "?"),
            getattr(order, "orderType", "?"),
            extra=_DOMAIN,
        )
        EClient.placeOrder(self, order_id, contract, order)

    async def request_emergency_global_cancel(self) -> None:
        """Cancel all orders — bypasses kill switch guard.

        Identical to ``request_global_cancel()`` except it calls
        ``_check_emergency_preconditions()`` (no kill switch check).
        Still acquires a rate limiter token.

        Used as the first step of the atomic liquidation protocol:
        cancel all working orders before submitting emergency
        liquidation orders.

        Requirements: 10.3, 10.4, 10.9 (execution_live.md §3).
        """
        self._check_emergency_preconditions("request_emergency_global_cancel")
        await self._acquire_rate_limit()

        from ibapi.order_cancel import OrderCancel

        EClient.reqGlobalCancel(self, OrderCancel())

    # ── 9.6: Historical / contract detail wrappers ───────────────────────

    async def request_historical_data(  # noqa: PLR0913
        self,
        req_id: int,
        contract: Any,
        end_date_time: str,
        duration_str: str,
        bar_size_setting: str,
        what_to_show: str,
        use_rth: int,
        format_date: int,
        keep_up_to_date: bool,
    ) -> None:
        """Request historical data via EClient.reqHistoricalData().

        Performs connection-state and kill-switch precondition checks,
        acquires rate limiter, then delegates to EClient.

        Unlike ``request_market_data()``, this does NOT store a subscription
        record — historical requests are one-shot, not persistent.

        Feature 4.3 prerequisite: consumed by ``GapFillCoordinator`` for
        reconnection gap-fill via duck-typed gateway injection.

        Parameters follow ``data_pipeline.md`` §16 ``reqHistoricalData``
        reference exactly.  ``chartOptions=[]`` is appended as the final
        positional argument per the IBKR API specification.
        """
        self._check_outbound_preconditions("request_historical_data")
        await self._acquire_rate_limit()
        EClient.reqHistoricalData(
            self,
            reqId=req_id,
            contract=contract,
            endDateTime=end_date_time,
            durationStr=duration_str,
            barSizeSetting=bar_size_setting,
            whatToShow=what_to_show,
            useRTH=use_rth,
            formatDate=format_date,
            keepUpToDate=keep_up_to_date,
            chartOptions=[],
        )

    async def request_contract_details(
        self,
        req_id: int,
        contract: Any,
    ) -> None:
        """Request contract details via EClient.reqContractDetails().

        Performs connection-state and kill-switch precondition checks,
        acquires rate limiter, then delegates to EClient.

        Feature 4.3 prerequisite: consumed by ``FeedManager`` to obtain
        ``tradingHours``/``liquidHours``/``timeZoneId`` for RTH
        determination via duck-typed gateway injection.
        """
        self._check_outbound_preconditions("request_contract_details")
        await self._acquire_rate_limit()
        EClient.reqContractDetails(self, req_id, contract)

    async def request_market_rule(self, rule_id: int) -> None:
        """Ask for the price steps of a market rule. The answer names the rule, not a request."""
        self._check_outbound_preconditions("request_market_rule")
        await self._acquire_rate_limit()
        EClient.reqMarketRule(self, rule_id)

    # ── 9.7: Heartbeat monitor ───────────────────────────────────────────

    async def _heartbeat_loop(self) -> None:
        """Two-phase dead-man's switch (Req 10.1-10.8).

        Phase 1 (passive): no event for timeout/2 -> reqCurrentTime() probe.
        Phase 2 (active): no event for another timeout/2 -> declare dead.
        """
        half_timeout = self._heartbeat_timeout_sec / 2.0
        logger.info(
            "Heartbeat monitor started (half_timeout=%.1fs)",
            half_timeout,
            extra=_DOMAIN,
        )
        try:
            while True:
                # Suspend during non-CONNECTED states (Req 10.7)
                if self._connection_state not in (ConnectionState.CONNECTED,):
                    await asyncio.sleep(half_timeout)
                    continue

                await asyncio.sleep(half_timeout)

                # Phase 1: check silence
                if self._last_event_timestamp is not None:
                    silence = (self._now_utc() - self._last_event_timestamp).total_seconds()
                else:
                    silence = half_timeout + 1

                if silence < half_timeout:
                    self._ping_pending = False
                    continue

                if not self._ping_pending:
                    # Phase 1 -> send probe (Req 10.3)
                    self._ping_pending = True
                    logger.debug("Heartbeat: sending reqCurrentTime probe", extra=_DOMAIN)
                    try:
                        EClient.reqCurrentTime(self)
                    except Exception:
                        logger.exception("Heartbeat probe failed", extra=_DOMAIN)
                    continue

                # Phase 2 -> declare dead (Req 10.4, 10.5)
                logger.warning(
                    "Heartbeat: connection dead (silence=%.1fs)",
                    silence,
                    extra=_DOMAIN,
                )
                self._ping_pending = False

                self._push_event(
                    {
                        "type": "heartbeat_timeout",
                        "timestamp": self._now_utc(),
                        "last_event_timestamp": self._last_event_timestamp or self._now_utc(),
                        "silence_duration_seconds": silence,
                    }
                )

                # Trigger reconnection
                if self._connection_state == ConnectionState.CONNECTED:
                    self._connection_state = ConnectionState.RECONNECTING

        except asyncio.CancelledError:
            logger.info("Heartbeat monitor cancelled", extra=_DOMAIN)

    # ── 9.9: Reconnection loop ───────────────────────────────────────────

    _RTH_BACKOFF_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0)
    _RTH_BUDGET_SECONDS: float = 30.0

    def _is_in_daily_restart_window(self) -> bool:
        """Check if current time falls within TWS daily restart window (Req 7.3)."""
        from zoneinfo import ZoneInfo

        eastern = ZoneInfo("US/Eastern")
        now_et = datetime.now(tz=eastern)
        current_hhmm = now_et.strftime("%H:%M")
        start = self._config.ibkr.daily_restart_window_start
        end = self._config.ibkr.daily_restart_window_end

        # Handle overnight windows (e.g. 23:40 -> 00:05)
        if start <= end:
            return start <= current_hhmm <= end
        return current_hhmm >= start or current_hhmm <= end

    async def _reconnection_loop(self) -> None:
        """Reconnection state machine with exponential backoff (Req 7.1-7.8)."""
        logger.info("Reconnection loop started", extra=_DOMAIN)
        self._connection_state = ConnectionState.RECONNECTING

        in_restart_window = self._is_in_daily_restart_window()
        tolerance = self._config.ibkr.daily_restart_tolerance_minutes
        budget = float(tolerance * 60) if in_restart_window else self._RTH_BUDGET_SECONDS
        elapsed = 0.0
        attempt = 0
        wrong_account = False

        while elapsed < budget:
            if self._kill_switch_event is not None and self._kill_switch_event.is_set():
                logger.warning("Kill switch active -- aborting reconnection", extra=_DOMAIN)
                self._connection_state = ConnectionState.DISCONNECTED
                return

            delay = self._RTH_BACKOFF_DELAYS[attempt % len(self._RTH_BACKOFF_DELAYS)]
            delay = min(delay, budget - elapsed)

            logger.info(
                "Reconnection attempt %d: waiting %.1fs (elapsed=%.1fs, budget=%.1fs)",
                attempt + 1,
                delay,
                elapsed,
                budget,
                extra=_DOMAIN,
            )
            await asyncio.sleep(delay)
            elapsed += delay
            attempt += 1

            try:
                if await self._attempt_reconnect(attempt):
                    return
            except WrongAccountError:
                wrong_account = True
                break  # already logged, and trying again would not help
        else:
            logger.critical(
                "Reconnection budget exhausted (%.1fs, %d attempts)",
                budget,
                attempt,
                extra=_DOMAIN,
            )
        self._push_event(
            {
                "type": "tws_fatal_disconnect",
                "timestamp": self._now_utc(),
                "budget_seconds": budget,
                "attempts": attempt,
                "wrong_account": wrong_account,
            }
        )
        self._connection_state = ConnectionState.DISCONNECTED

    async def _attempt_reconnect(self, attempt: int) -> bool:
        """Single reconnection attempt. Returns True on success."""
        self._connection_state = ConnectionState.CONNECTING
        self._handshake_event = asyncio.Event()
        self._accounts = None

        # Clean up the old ibapi message-loop thread from the crashed
        # connection BEFORE calling EClient.connect().  Without this,
        # the old thread may still be running (or dying with a TypeError
        # in ibapi's internal reader) when the new connect() call
        # reinitialises the socket, causing race conditions and janus
        # queue corruption.  See live test diagnosis 2026-09-15.
        self._cleanup_thread()

        # Reset ibapi's internal connection state so EClient.connect()
        # doesn't short-circuit with "Already connected".  A raw socket
        # close (simulating a network drop) doesn't trigger ibapi's
        # reset(), leaving connState stale.  We call setConnState()
        # rather than the full reset() to preserve our own state
        # (janus queue, consumers, subscriptions) while clearing
        # ibapi's internal conn/reader/serverVersion references.
        try:
            EClient.disconnect(self)
        except Exception:
            logger.debug("EClient.disconnect() during reconnect cleanup — suppressed", extra=_DOMAIN)

        try:
            await asyncio.to_thread(
                EClient.connect,
                self,
                self._host,
                self._port,
                self._client_id,
            )
            if not self.isConnected():
                logger.warning("Reconnect attempt %d: not connected", attempt, extra=_DOMAIN)
                self._connection_state = ConnectionState.RECONNECTING
                return False

            self._msg_loop_thread = threading.Thread(
                target=self.run,
                name="ibapi-msg-loop",
                daemon=True,
            )
            self._msg_loop_thread.start()

            try:
                await asyncio.wait_for(
                    self._handshake_event.wait(),
                    timeout=self._heartbeat_timeout_sec,
                )
            except TimeoutError:
                logger.warning("Reconnect attempt %d: handshake timeout", attempt, extra=_DOMAIN)
                self._cleanup_thread()
                self._connection_state = ConnectionState.RECONNECTING
                return False

            await self._check_account()

            self._connection_state = ConnectionState.CONNECTED
            replayed = self._replay_subscriptions()

            # Restart heartbeat monitor after reconnection
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

            self._push_event(
                {
                    "type": "reconnection_complete",
                    "timestamp": self._now_utc(),
                    "resubscribed_count": replayed,
                }
            )
            logger.info(
                "Reconnected after %d attempt(s), replayed %d subscription(s)",
                attempt,
                replayed,
                extra=_DOMAIN,
            )
            return True

        except WrongAccountError:
            EClient.disconnect(self)
            self._cleanup_thread()
            self._connection_state = ConnectionState.DISCONNECTED
            raise
        except Exception:
            logger.exception("Reconnect attempt %d failed", attempt, extra=_DOMAIN)
            self._cleanup_thread()
            self._connection_state = ConnectionState.RECONNECTING
            return False

    def _replay_subscriptions(self) -> int:
        """Re-subscribe all active market data after reconnection (Req 7.4)."""
        replayed = 0
        for sub in list(self._subscriptions.values()):
            try:
                EClient.reqMktData(
                    self,
                    sub.req_id,
                    sub.contract,
                    sub.generic_tick_list,
                    sub.snapshot,
                    sub.regulatory_snapshot,
                    [],
                )
                replayed += 1
            except Exception:
                logger.exception("Failed to replay subscription %d", sub.req_id, extra=_DOMAIN)
        return replayed

    # ── 9.13: Kill switch ─────────────────────────────────────────────────

    def _enqueue_kill_signal(self) -> None:
        """Emergency kill switch bypass (Req 11.1-11.7).

        Uses loop.call_soon_threadsafe() -- the ONLY permitted use in the
        codebase (scoped exception per tech_constraints.md §2).
        Callable from ANY thread. Idempotent.
        """
        # Idempotency check (Req 11.5)
        if self._kill_switch_event is not None and self._kill_switch_event.is_set():
            return

        logger.critical("Kill switch activated", extra=_DOMAIN)

        # Create event if needed, then set via call_soon_threadsafe (Req 11.1)
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            # No event loop -- set directly (covers edge case in tests)
            if self._kill_switch_event is None:
                self._kill_switch_event = asyncio.Event()
            self._kill_switch_event.set()
            return

        if self._kill_switch_event is None:
            self._kill_switch_event = asyncio.Event()

        def _set_kill() -> None:
            if self._kill_switch_event is not None:
                self._kill_switch_event.set()

        loop.call_soon_threadsafe(_set_kill)

        # reqGlobalCancel only when CONNECTED (Req 11.3, 11.6)
        if self._connection_state == ConnectionState.CONNECTED:
            try:
                from ibapi.order_cancel import OrderCancel

                EClient.reqGlobalCancel(self, OrderCancel())
            except Exception:
                logger.exception(
                    "reqGlobalCancel failed during kill switch",
                    extra=_DOMAIN,
                )

        # Push event to janus (Req 11.7)
        try:
            self._push_event(
                {
                    "type": "kill_switch_activated",
                    "timestamp": self._now_utc(),
                    "source_thread": threading.current_thread().name,
                }
            )
        except Exception:
            logger.exception(
                "Failed to push kill_switch_activated event",
                extra=_DOMAIN,
            )
