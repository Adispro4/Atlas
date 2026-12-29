"""Semantic type aliases and structural protocols for common identifiers.

Zero internal imports — this module is a leaf dependency that any
other src/core/ module can import without circular dependency risk.

Protocols defined here allow ``src/core/context.py`` to reference
gateway-layer interfaces without importing from ``src/gateway/``,
preserving the unidirectional dependency DAG (architecture.md §4).
"""

from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable


__all__: list[str] = [
    "NotifierProtocol",
    "OrderId",
    "OrderIdDispenserProtocol",
    "PermId",
    "RateLimiterProtocol",
    "StrategyName",
    "SymbolPriceProvider",
    "TickerId",
]

type TickerId = int
"""IBKR request/ticker identifier."""

type OrderId = int
"""IBKR order identifier (session-scoped)."""

type PermId = int
"""IBKR permanent order identifier (persistent across sessions)."""

type StrategyName = str
"""Human-readable strategy name matching BaseStrategy.name property."""


# ── Structural Protocols (DAG-safe gateway interface contracts) ────────────────


@runtime_checkable
class RateLimiterProtocol(Protocol):
    """Protocol for the outbound message rate limiter (Feature 4.2).

    Structural match for ``src.gateway.rate_limiter.TokenBucketRateLimiter``
    and the identical protocol in ``src.gateway.gateway``.  Defined here so
    ``LiveContext`` can reference the type without importing from ``src/gateway/``.
    """

    async def acquire(self) -> None: ...


@runtime_checkable
class SymbolPriceProvider(Protocol):
    """Protocol for per-symbol last-price lookups (B-032).

    Structural match for any class that can supply the most recent
    known price for a given symbol.  Used by ``RiskGate`` Gate 6
    (portfolio concentration) to compute accurate per-position
    mark-to-market notional values.

    Returns ``None`` when no price is available for the symbol.
    """

    def get_last_price(self, symbol: str) -> Decimal | None: ...


@runtime_checkable
class OrderIdDispenserProtocol(Protocol):
    """Protocol for the centralised order ID allocator (GW-08).

    Structural match for ``src.gateway.order_ids.OrderIdDispenser``.
    Defined here so ``LiveContext`` can reference the type without
    importing from ``src/gateway/``.
    """

    def seed(self, next_valid_id: int) -> None: ...

    def allocate(self, count: int = 1) -> tuple[int, ...]: ...

    @property
    def last_allocated_id(self) -> int | None: ...

    @property
    def next_id(self) -> int: ...

    @property
    def is_seeded(self) -> bool: ...


@runtime_checkable
class NotifierProtocol(Protocol):
    """Protocol for notification/alerting delivery (Phase 6.1).

    Structural match for the future ``TelegramNotifier`` and any other
    notification backend.  Defined here so ``LiveContext`` and all
    execution-layer consumers can reference the type without importing
    the ``src/notifications/`` package.

    Consumers guard calls with ``if self._notifier is not None:``
    and ``await self._notifier.send_alert(...)``.
    """

    async def send_alert(
        self,
        severity: Literal["CRITICAL", "HIGH", "INFO"],
        event_type: str,
        message: str,
        strategy_name: str | None = None,
    ) -> None: ...
