"""Canonical Pydantic event models for all TWS callback event types.

Single source of truth for every event schema pushed through the janus
bridge from ``IBKRGateway`` callbacks.  Each model uses ``strict=True``
per ``contracts.md`` §5.

Consumers at trust boundaries (``src/execution/``, ``src/gateway/`` DEBUG
mode) validate incoming event dicts against these models.  The gateway
pushes raw dicts onto janus — validation happens at the consumer side.

Fields that ALL consumers rely on are required (no defaults).  Fields
used only by some consumers (e.g. gateway-only or execution-enrichment
fields) carry defaults so that each consumer can validate with only its
necessary subset.

Dependency constraints (architecture.md §3):
  - ``src/core/`` is dependency-free from ``src/gateway/``, ``src/execution/``,
    ``src/backtest/``, ``src/dashboard/``.  This module contains only Pydantic
    data models with no business logic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


__all__: list[str] = [
    "AccountValueEvent",
    "BaseGatewayEvent",
    "CommissionReportEvent",
    "ConnectionEvent",
    "ContractDetailsEvent",
    "CurrentTimeEvent",
    "ErrorEvent",
    "ExecDetailsEndEvent",
    "ExecDetailsEvent",
    "FatalDisconnectEvent",
    "HeartbeatTimeoutEvent",
    "HistoricalDataEndEvent",
    "HistoricalDataEvent",
    "KillSwitchEvent",
    "OpenOrderEvent",
    "OrderStatusEvent",
    "PortfolioUpdateEvent",
    "PositionEvent",
    "ReconnectionEvent",
    "TickPriceEvent",
    "TickSizeEvent",
]


def _now_utc() -> datetime:
    """Default factory for timestamp fields — current UTC datetime."""
    return datetime.now(tz=UTC)


# ── Base Event Model ──────────────────────────────────────────────────────────


class BaseGatewayEvent(BaseModel):
    """Base model for all gateway events.

    Every event pushed to janus has ``type`` and ``timestamp``.
    ``strict=True`` catches type mismatches at the trust boundary
    rather than silently coercing (contracts.md §5).
    """

    model_config = {"strict": True}

    type: str
    timestamp: datetime


# ── Connection Events ─────────────────────────────────────────────────────────


class ConnectionEvent(BaseGatewayEvent):
    """connected, connection_closed, next_valid_id events."""

    order_id: int | None = None


# ── Error Event ───────────────────────────────────────────────────────────────


class ErrorEvent(BaseGatewayEvent):
    """IBKR error event with full classification.

    Only ``error_code`` is required — if absent, the event is unusable.
    All other fields carry defaults so that consumers needing only a
    subset (e.g. execution layer: error_code + order_id + strategy_name)
    can validate without providing the full gateway field set.

    Gateway fields (always present in raw events from janus):
      req_id, error_code, error_string, error_time, severity,
      error_policy, advanced_order_reject_json.

    Execution enrichment fields (added by dispatcher/execution layer):
      order_id, strategy_name, symbol.
    """

    type: str = "error"
    timestamp: datetime = Field(default_factory=_now_utc)
    error_code: int
    # Gateway fields — defaults for consumer flexibility
    req_id: int = -1
    error_string: str = ""
    error_time: int = 0
    severity: str = ""
    error_policy: dict[str, Any] = Field(default_factory=dict)
    advanced_order_reject_json: str = ""
    # Execution enrichment — defaults for raw gateway events
    order_id: int = 0
    strategy_name: str = ""
    symbol: str = ""


# ── Market Data Events ────────────────────────────────────────────────────────


class TickPriceEvent(BaseGatewayEvent):
    """tickPrice callback event."""

    type: str = "tick_price"
    req_id: int
    tick_type: int
    price: float
    attribs: dict[str, bool] = Field(default_factory=dict)


class TickSizeEvent(BaseGatewayEvent):
    """tickSize callback event."""

    type: str = "tick_size"
    req_id: int
    tick_type: int
    size: float


class HistoricalDataEvent(BaseGatewayEvent):
    """historicalData callback event."""

    type: str = "historical_data"
    req_id: int
    bar: dict[str, Any]


class HistoricalDataEndEvent(BaseGatewayEvent):
    """historicalDataEnd callback event."""

    type: str = "historical_data_end"
    req_id: int
    start: str
    end: str


# ── Order Events ──────────────────────────────────────────────────────────────


class OrderStatusEvent(BaseGatewayEvent):
    """orderStatus callback event — unified across gateway and execution.

    Only ``order_id`` and ``status`` are required — the minimum fields
    that make an order-status event meaningful.  All other fields carry
    defaults so that consumers needing only a subset can validate without
    providing the full gateway field set.

    Gateway fields (always present in raw events from janus):
      order_id, status, filled, remaining, avg_fill_price, perm_id,
      parent_id, last_fill_price, client_id, why_held, mkt_cap_price.

    Execution enrichment fields (added by dispatcher/execution layer):
      strategy_name, symbol, action.
    """

    type: str = "order_status"
    timestamp: datetime = Field(default_factory=_now_utc)
    order_id: int
    status: str
    filled: float = 0.0
    remaining: float = 0.0
    avg_fill_price: float = 0.0
    perm_id: int = 0
    # Always present from gateway; defaults for consumer flexibility
    parent_id: int = 0
    last_fill_price: float = 0.0
    client_id: int = 0
    why_held: str = ""
    mkt_cap_price: float = 0.0
    # Execution enrichment — defaults for raw gateway events
    strategy_name: str = ""
    symbol: str = ""
    action: str = "BUY"


class OpenOrderEvent(BaseGatewayEvent):
    """openOrder callback event."""

    type: str = "open_order"
    order_id: int
    contract: dict[str, Any]
    order: dict[str, Any]
    order_state: dict[str, Any]


# ── Position Events ───────────────────────────────────────────────────────────


class PositionEvent(BaseGatewayEvent):
    """position callback event."""

    type: str = "position"
    account: str
    contract: dict[str, Any]
    position: float
    avg_cost: float


# ── System Events ─────────────────────────────────────────────────────────────


class HeartbeatTimeoutEvent(BaseGatewayEvent):
    """Heartbeat declared connection dead."""

    type: str = "heartbeat_timeout"
    last_event_timestamp: datetime
    silence_duration_seconds: float


class KillSwitchEvent(BaseGatewayEvent):
    """Kill switch activated."""

    type: str = "kill_switch_activated"
    source_thread: str


class ReconnectionEvent(BaseGatewayEvent):
    """Reconnection completed successfully."""

    type: str = "reconnection_complete"
    resubscribed_count: int


class FatalDisconnectEvent(BaseGatewayEvent):
    """Reconnection budget exhausted."""

    type: str = "tws_fatal_disconnect"
    budget_seconds: float
    attempts: int
    wrong_account: bool = False
    """TWS came back, but logged in to an account that this process must not trade."""


# ── Contract Events ───────────────────────────────────────────────────────────


class ContractDetailsEvent(BaseGatewayEvent):
    """contractDetails callback event with structured field extraction."""

    type: str = "contract_details"
    req_id: int
    contract_details: dict[str, Any]


class MarketRuleEvent(BaseGatewayEvent):
    """marketRule callback event: the lowest price and the price step of each range."""

    type: str = "market_rule"
    market_rule_id: int
    steps: list[tuple[float, float]]


# ── Time Events ───────────────────────────────────────────────────────────────


class CurrentTimeEvent(BaseGatewayEvent):
    """currentTime callback event (heartbeat probe response)."""

    type: str = "current_time"
    server_time: int


# ── Execution Report Events ──────────────────────────────────────────────────


class ExecDetailsEvent(BaseGatewayEvent):
    """execDetails callback event — execution report for a filled order.

    Core fields (required by all consumers):
      req_id, perm_id, order_id, exec_id, side, shares, price, contract.

    Extended fields (always present from gateway; defaults provided so
    consumers needing only core fields can construct/validate):
      time, account, exchange, avg_price, cum_qty, client_id.
    """

    type: str = "exec_details"
    req_id: int
    perm_id: int
    order_id: int
    exec_id: str
    side: str
    shares: float
    price: float
    contract: dict[str, Any]
    # Always present from gateway; defaults for consumer flexibility
    time: str = ""
    account: str = ""
    exchange: str = ""
    avg_price: float = 0.0
    cum_qty: float = 0.0
    client_id: int = -1


class ExecDetailsEndEvent(BaseGatewayEvent):
    """execDetailsEnd callback — terminal marker for execution reports."""

    type: str = "exec_details_end"
    req_id: int


class CommissionReportEvent(BaseGatewayEvent):
    """commissionReport callback — commission and realized PnL for a fill."""

    type: str = "commission_report"
    exec_id: str
    commission: float
    currency: str
    realized_pnl: float


class PortfolioUpdateEvent(BaseGatewayEvent):
    """updatePortfolio callback — a held position and the broker's price for it."""

    type: str = "portfolio_update"
    contract: dict[str, Any]
    position: float
    market_price: float


class AccountValueEvent(BaseGatewayEvent):
    """updateAccountValue callback — one figure for the whole account."""

    type: str = "account_value"
    key: str
    value: float
