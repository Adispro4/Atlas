"""Shared position reconciliation utilities.

Extracted from ``BootReconciler`` (Feature 4.6) to enable reuse by
``PositionMonitor`` (Feature 9.2) without coupling to the boot
reconciliation lifecycle.

Dependency constraints:
  - Imports only from ``src/core/`` (precision).
  - No imports from ``src/gateway/``, ``src/backtest/``, or ``src/dashboard/``.
  - Does NOT import ``BootReconciler`` or any other ``src/execution/`` class
    (avoids circular dependency — callers inject the ``VirtualLedger``).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from collections.abc import Iterable

    from src.execution.orders.execution import VirtualLedger


__all__: list[str] = [
    "DEFAULT_IDENTITY_SUFFIX",
    "build_contract_identity",
    "compute_net_virtual_positions",
    "newest_positions",
    "validate_position_event",
]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag per product_requirements.md §3."""

DEFAULT_IDENTITY_SUFFIX: tuple[str, str, str] = ("STK", "SMART", "USD")
"""Fallback ``(secType, exchange, currency)`` when no broker-reported
identity is available for a symbol.  Correct for US equities on
SMART routing — the only asset class at current project scope.

When CT-01 (multi-asset contract model) adds secType/exchange/currency
to ``VirtualPosition``, this fallback becomes unnecessary.
"""


def validate_position_event(event: dict[str, Any]) -> bool:
    """Validate a position event at the reconciliation trust boundary.

    Checks that *event* contains:

    - ``contract`` dict with ``symbol``, ``secType``, ``exchange``,
      ``currency`` (all strings).
    - ``position`` (numeric).
    - ``avg_cost`` (numeric).

    Returns ``True`` if valid, ``False`` (with WARNING log) if not.

    Logic extracted verbatim from
    ``BootReconciler._validate_position_event()``.
    """
    try:
        contract = event.get("contract")
        if not isinstance(contract, dict):
            raise ValueError("missing or invalid 'contract' dict")
        for key in ("symbol", "secType", "exchange", "currency"):
            if key not in contract or not isinstance(contract[key], str):
                raise ValueError(f"contract missing or invalid '{key}'")
        position = event.get("position")
        if not isinstance(position, int | float):
            raise ValueError("missing or invalid 'position' (must be numeric)")
        avg_cost = event.get("avg_cost")
        if not isinstance(avg_cost, int | float):
            raise ValueError("missing or invalid 'avg_cost' (must be numeric)")
    except (ValueError, TypeError) as exc:
        logger.warning(
            "Invalid position event skipped: %s — event=%s",
            exc,
            event,
            extra=_DOMAIN,
        )
        return False
    return True


def build_contract_identity(contract_dict: dict[str, Any]) -> tuple[str, str, str, str]:
    """Extract the contract identity tuple from a gateway contract dict.

    Returns ``(symbol, secType, exchange, currency)``.

    Logic extracted verbatim from
    ``BootReconciler._build_contract_identity()``.
    """
    return (
        contract_dict.get("symbol", ""),
        contract_dict.get("secType", ""),
        contract_dict.get("exchange", ""),
        contract_dict.get("currency", ""),
    )


def newest_positions(events: Iterable[dict[str, Any]]) -> dict[tuple[str, str, str, str], Decimal]:
    """Positions by contract identity, from position events in the order they arrived.

    TWS keeps reporting positions after a request, and repeats some. Each
    report replaces the one before it for that contract.
    """
    newest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        if event.get("type") == "position" and validate_position_event(event):
            symbol, sec_type, _exchange, currency = build_contract_identity(event["contract"])
            # The exchange is left out because it can differ between reports.
            newest[(symbol, sec_type, currency)] = event
    return {
        build_contract_identity(event["contract"]): to_execution_decimal(event["position"]) for event in newest.values()
    }


def compute_net_virtual_positions(
    ledger: VirtualLedger,
    physical_identity_map: dict[str, tuple[str, str, str, str]] | None = None,
) -> dict[tuple[str, str, str, str], Decimal]:
    """Compute net virtual position per contract identity.

    Groups all strategy positions by ``(symbol, secType, exchange,
    currency)`` and sums quantities using ``Decimal`` arithmetic.

    Since ``VirtualPosition`` only stores ``symbol`` (no secType,
    exchange, currency), the method resolves full contract identity
    via *physical_identity_map* — a symbol→identity lookup built
    from broker-reported positions during reconciliation.
    If a symbol appears in the physical map, the broker's identity
    tuple is used (ensuring the virtual key matches the physical
    key for the same symbol).  Otherwise, ``DEFAULT_IDENTITY_SUFFIX``
    is applied as a fallback.

    Parameters
    ----------
    ledger : VirtualLedger
        The virtual ledger to read positions from.
    physical_identity_map : dict[str, tuple] or None
        Mapping of symbol → full contract identity tuple, built
        from the broker's ``reqPositions()`` response.  When ``None``,
        all symbols fall back to ``DEFAULT_IDENTITY_SUFFIX``.

    Returns
    -------
    dict[tuple[str, str, str, str], Decimal]
        Mapping of contract identity → net quantity (algebraic sum
        across all strategies).
    """
    if physical_identity_map is None:
        physical_identity_map = {}

    net_positions: dict[tuple[str, str, str, str], Decimal] = {}
    all_positions = ledger.get_all_positions()

    for strategy_positions in all_positions.values():
        for position in strategy_positions.values():
            identity = physical_identity_map.get(
                position.symbol,
                (position.symbol, *DEFAULT_IDENTITY_SUFFIX),
            )
            current = net_positions.get(identity, Decimal("0"))
            net_positions[identity] = current + position.quantity

    return net_positions
