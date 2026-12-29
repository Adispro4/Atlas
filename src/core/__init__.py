"""Public API surface for the src.core package.

Re-exports all stable interfaces consumed by downstream modules.
Contains only imports and the __all__ declaration — no logic.
"""

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.const import MIN_SUPPORTED_SERVER_VERSION, SYMBOL_PATTERN
from src.core.context import LiveContext
from src.core.errors import (
    IBKR_ERROR_CLASSIFICATION,
    BundleIngestError,
    CapitalAllocationError,
    ConfigurationError,
    IBKRConnectionError,
    IBKRError,
    PrecisionError,
    ReportingError,
    ZiplineCompatibilityError,
)
from src.core.events import BaseGatewayEvent
from src.core.logging import configure_logging
from src.core.precision import to_execution_decimal
from src.core.request_ids import RequestIdDispenser
from src.core.types import NotifierProtocol, OrderId, PermId, StrategyName, TickerId


__all__: list[str] = [
    "IBKR_ERROR_CLASSIFICATION",
    "MIN_SUPPORTED_SERVER_VERSION",
    "SYMBOL_PATTERN",
    "BaseGatewayEvent",
    "BundleIngestError",
    "CapitalAllocationError",
    "ConfigurationError",
    "IBKRConnectionError",
    "IBKRError",
    "LiveContext",
    "NotifierProtocol",
    "OrderId",
    "PermId",
    "PrecisionError",
    "ReportingError",
    "RequestIdDispenser",
    "StrategyName",
    "SystemConfig",
    "TickerId",
    "ZiplineCompatibilityError",
    "configure_logging",
    "load_and_validate_config",
    "resolve_config_path",
    "to_execution_decimal",
]
