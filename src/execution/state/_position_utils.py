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
    from collections.abc import Callable, Iterable

    from src.execution.orders.execution import VirtualLedger


__all__: list[str] = [
    "DEFAULT_IDENTITY_SUFFIX",
    "broker_costs",
    "build_contract_identity",
    "compute_net_virtual_positions",
    "identity_by_symbol",
    "newest_positions",
    "validate_position_event",
]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag per product_requirements.md §3."""

DEFAULT_IDENTITY_SUFFIX: tuple[str, str, str] = ("STK", "SMART", "USD")
"""``(secType, exchange, currency)`` of a US stock, when the broker reports no such position.

The position's own currency replaces the last one.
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


def _is_position(event: dict[str, Any]) -> bool:
    """Whether *event* reports a position that Atlas could hold.

    TWS lists converted money among the positions as well: 10,000 GBP sold for
    dollars is a position of -10,000 in GBP with the type ``CASH``. That is
    cash, which ``PriceBook`` knows, and no position of a strategy.
    """
    return event.get("type") == "position" and validate_position_event(event) and event["contract"]["secType"] != "CASH"


def newest_positions(events: Iterable[dict[str, Any]]) -> dict[tuple[str, str, str, str], Decimal]:
    """Positions by contract identity, from position events in the order they arrived.

    TWS keeps reporting positions after a request, and repeats some. Each
    report replaces the one before it for that contract.
    """
    newest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        if _is_position(event):
            symbol, sec_type, _exchange, currency = build_contract_identity(event["contract"])
            # The exchange is left out because it can differ between reports.
            newest[(symbol, sec_type, currency)] = event
    return {
        build_contract_identity(event["contract"]): to_execution_decimal(event["position"]) for event in newest.values()
    }


def broker_costs(events: Iterable[dict[str, Any]]) -> dict[str, dict[str, Decimal]]:
    """What one share of each position cost on average, by symbol and currency."""
    costs: dict[str, dict[str, Decimal]] = {}
    for event in events:
        if _is_position(event):
            contract = event["contract"]
            costs.setdefault(contract["symbol"], {})[contract["currency"]] = to_execution_decimal(event["avg_cost"])
    return costs


def identity_by_symbol(
    physical: Iterable[tuple[str, str, str, str]], currency_of: Callable[[str], str]
) -> dict[str, tuple[str, str, str, str]]:
    """The broker's identity of each symbol, in the currency that Atlas trades it in.

    One ticker can have listings in several currencies, such as VUSA in London
    and Amsterdam. A position in another currency is not the one of Atlas.
    """
    return {identity[0]: identity for identity in physical if identity[3] == currency_of(identity[0])}


def compute_net_virtual_positions(
    ledger: VirtualLedger,
    physical_identity_map: dict[str, tuple[str, str, str, str]] | None = None,
) -> dict[tuple[str, str, str, str], Decimal]:
    """Compute net virtual position per contract identity.

    Groups all strategy positions by ``(symbol, secType, exchange,
    currency)`` and sums quantities using ``Decimal`` arithmetic.

    The exchange is resolved via *physical_identity_map* — a
    symbol→identity lookup built from broker-reported positions during
    reconciliation.  If a symbol appears there in the currency of the
    position, the broker's identity tuple is used (ensuring the virtual
    key matches the physical key).  Otherwise, ``DEFAULT_IDENTITY_SUFFIX``
    and the position's currency are applied as a fallback.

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
            identity = physical_identity_map.get(position.symbol)
            if identity is None or identity[3] != position.currency:
                identity = (position.symbol, *DEFAULT_IDENTITY_SUFFIX[:2], position.currency)
            current = net_positions.get(identity, Decimal("0"))
            net_positions[identity] = current + position.quantity

    return net_positions
