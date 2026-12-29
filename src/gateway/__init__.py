"""TWS Gateway package -- connection lifecycle, janus bridge, event dispatch.

Public API exports for cross-package consumption.

Dependency constraints (architecture.md S4):
  - src/gateway/ MUST NOT import from src/backtest/ or src/execution/.
"""

from src.gateway.gateway import (
    KNOWN_EVENT_TYPES,
    ConnectionState,
    IBKRGateway,
    RateLimiterProtocol,
)
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


__all__: list[str] = [
    "KNOWN_EVENT_TYPES",
    "AsyncTokenBucketRateLimiter",
    "ConnectionState",
    "IBKRGateway",
    "OrderIdDispenser",
    "RateLimiterProtocol",
]
