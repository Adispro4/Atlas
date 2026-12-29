"""Capital allocation engine — per-strategy capital envelopes (CA-01 through CA-05).

Implements the ``CapitalReservationChecker`` protocol consumed by Risk Gate 7
in ``src/execution/risk.py``.  All monetary arithmetic uses ``decimal.Decimal``
exclusively.  No dedicated persistence — capital state is derived from three
inputs: ``SystemConfig.capital.strategy_weights``, ``account_equity`` (injected
via setter), and ``VirtualLedger`` positions (read on every call).

Thread safety: accessed exclusively from the asyncio event loop thread.
No ``threading.Lock`` needed (``tech_constraints.md`` §2).

Feature: 5.2 — Capital Allocation & Weight Binding
Requirement IDs: CA-01, CA-02, CA-03, CA-04, CA-05
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
from src.core.errors import ConfigurationError
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    import asyncio

    from src.core.config import SystemConfig
    from src.execution.orders.execution import VirtualLedger

__all__: list[str] = ["CapitalAllocator", "CapitalSummary"]

logger = logging.getLogger(__name__)

# ── Sentinel constants ────────────────────────────────────────────────────────

_ZERO: Decimal = Decimal("0")
_ONE: Decimal = Decimal("1")

# ── Domain tags for structured logging ────────────────────────────────────────

_STRATEGY_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
_ORDER_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
_SYSTEM_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}


# ── CapitalSummary — frozen dataclass ─────────────────────────────────────────


@dataclass(frozen=True)
class CapitalSummary:
    """Read-only snapshot of a strategy's capital state.

    Not a Pydantic model — this is a computed view, not a validation
    boundary.  All monetary fields use ``decimal.Decimal``.
    """

    strategy_name: str
    weight: Decimal
    allocated: Decimal
    exposure: Decimal
    available: Decimal


# ── CapitalAllocator — runtime capital engine ─────────────────────────────────


class CapitalAllocator:
    """Per-strategy capital envelope manager (CA-01 through CA-05).

    Implements the ``CapitalReservationChecker`` protocol consumed by
    Risk Gate 7 in ``src/execution/risk.py``.

    All monetary arithmetic uses ``decimal.Decimal`` exclusively.
    No dedicated persistence — capital state is derived from config,
    account equity, and VirtualLedger positions.

    Thread safety: accessed exclusively from the asyncio event loop
    thread.  No ``threading.Lock`` needed (``tech_constraints.md`` §2).
    """

    def __init__(
        self,
        config: SystemConfig,
        ledger: VirtualLedger,
        kill_switch_event: asyncio.Event,
    ) -> None:
        self._config: SystemConfig = config
        self._ledger: VirtualLedger = ledger
        self._kill_switch_event: asyncio.Event = kill_switch_event
        self._account_equity: Decimal | None = None

        # ── Validate and convert weights ─────────────────────────────
        self._weights: dict[str, Decimal] = {}

        for key, value in config.capital.strategy_weights.items():
            # Validate key pattern
            if not NAME_PATTERN.match(key) or len(key) > NAME_MAX_LENGTH:
                raise ConfigurationError(
                    f"Invalid strategy weight key '{key}': must match "
                    f"^[a-z][a-z0-9_]*$ and be 1-{NAME_MAX_LENGTH} chars"
                )

            # Validate value range (finite, > 0.0, <= 1.0)
            # to_execution_decimal() handles NaN/Inf by raising PrecisionError
            decimal_weight = to_execution_decimal(value)

            if decimal_weight <= _ZERO:
                raise ConfigurationError(f"Strategy weight for '{key}' must be > 0.0, got {value}")
            if decimal_weight > _ONE:
                raise ConfigurationError(f"Strategy weight for '{key}' must be <= 1.0, got {value}")

            self._weights[key] = decimal_weight

        # Validate sum of all weights <= 1.0
        total = sum(self._weights.values(), _ZERO)
        if total > _ONE:
            raise ConfigurationError(f"Sum of strategy weights ({total:.4f}) exceeds 1.0")

        # ── Log weight state ─────────────────────────────────────────
        if not self._weights:
            logger.warning(
                "No strategies have capital allocated",
                extra=_STRATEGY_DOMAIN,
            )
        elif total < _ONE:
            unallocated = _ONE - total
            logger.info(
                "Unallocated capital fraction: %s held as cash reserve",
                f"{unallocated:.4f}",
                extra=_STRATEGY_DOMAIN,
            )

    # ── Gate 7 protocol implementation ────────────────────────────────────────

    def check(self, strategy_name: str, notional: Decimal) -> bool:
        """Return True if the strategy has sufficient capital for the proposed order.

        Implements ``CapitalReservationChecker`` protocol
        (``execution_live.md`` §9 Gate 7).
        """
        # Step 1: Kill switch check
        if self._kill_switch_event.is_set():
            logger.warning(
                "Capital check rejected: kill switch active — strategy=%s",
                strategy_name,
                extra=_ORDER_DOMAIN,
            )
            return False

        # Step 2: Zero/negative notional shortcut
        if notional <= _ZERO:
            return True

        # Step 3: Unknown strategy check
        if strategy_name not in self._weights:
            logger.warning(
                "Capital check rejected: unknown strategy '%s' — no capital allocation",
                strategy_name,
                extra=_ORDER_DOMAIN,
            )
            return False

        # Step 4: Equity unavailable check
        if self._account_equity is None:
            logger.warning(
                "Capital check rejected: account equity unavailable — strategy=%s",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return False

        # Step 5: Compute available capital
        allocated = self._account_equity * self._weights[strategy_name]
        exposure = self._compute_exposure(strategy_name)
        available = allocated - exposure

        # Step 6: Decision
        return available >= notional

    # ── Private helpers ───────────────────────────────────────────────────────

    def _compute_exposure(self, strategy_name: str) -> Decimal:
        """Current value of all positions of this strategy.

        Allocated capital follows the current value of the account, so a
        position counts at its current value too, not at its cost.
        """
        positions = self._ledger.get_positions_for_strategy(strategy_name)
        total = _ZERO
        for pos in positions.values():
            if pos.side != "FLAT":
                total += abs(pos.quantity * pos.avg_entry_price + pos.unrealized_pnl)
        return total

    @property
    def account_equity(self) -> Decimal | None:
        """Newest valid account equity, or ``None`` if none has arrived yet."""
        return self._account_equity

    # ── Equity injection ──────────────────────────────────────────────────────

    def update_account_equity(self, equity: Decimal) -> None:
        """Replace stored account equity with the provided value.

        Invalid values (non-positive, NaN, sNaN, Infinity) are silently
        rejected with a WARNING — previous equity is retained.
        """
        if not equity.is_finite() or equity <= _ZERO:
            logger.warning(
                "Rejected invalid account equity update: %s (previous: %s)",
                equity,
                self._account_equity,
                extra=_SYSTEM_DOMAIN,
            )
            return

        if equity != self._account_equity:
            logger.info(
                "Account equity updated: %s -> %s",
                self._account_equity,
                equity,
                extra=_SYSTEM_DOMAIN,
            )
        self._account_equity = equity

    # ── Activation gate ───────────────────────────────────────────────────────

    def validate_activation(self, strategy_name: str) -> None:
        """Raise ``ConfigurationError`` if the strategy cannot activate.

        Called from ``StrategyDispatcher._activate_single_strategy()``
        between Step 5 (duplicate check) and Step 7 (DB state check).

        Checks that it has a weight and that the account equity is known.
        Holding more than its share only logs a warning. That happens when
        equity falls or a weight is lowered, and a strategy that is refused
        could not reduce its positions. The risk gate blocks new entries.
        """
        # Check (a): Weight exists
        if strategy_name not in self._weights:
            raise ConfigurationError(f"Strategy '{strategy_name}' has no capital weight configured")

        # Check (b): Equity available
        if self._account_equity is None:
            raise ConfigurationError(f"Strategy '{strategy_name}' cannot activate: account equity not yet available")

        # Check (c): Not over-allocated
        allocated = self._account_equity * self._weights[strategy_name]
        exposure = self._compute_exposure(strategy_name)
        if exposure > allocated:
            logger.warning(
                "Strategy '%s' holds more than its share of the account: exposure=%s, allocated=%s",
                strategy_name,
                exposure,
                allocated,
                extra=_STRATEGY_DOMAIN,
            )

    # ── Visibility methods ────────────────────────────────────────────────────

    def get_capital_summary(self, strategy_name: str) -> CapitalSummary:
        """Return a read-only snapshot of the strategy's capital state.

        Raises ``KeyError`` if *strategy_name* is not in the weight config.
        """
        if strategy_name not in self._weights:
            raise KeyError(strategy_name)

        weight = self._weights[strategy_name]
        allocated = self._account_equity * weight if self._account_equity is not None else _ZERO
        exposure = self._compute_exposure(strategy_name)
        available = max(allocated - exposure, _ZERO)

        return CapitalSummary(
            strategy_name=strategy_name,
            weight=weight,
            allocated=allocated,
            exposure=exposure,
            available=available,
        )

    def get_all_summaries(self) -> dict[str, CapitalSummary]:
        """Return one ``CapitalSummary`` per configured weight key."""
        return {name: self.get_capital_summary(name) for name in self._weights}

    def log_orphaned_weights(self, active_strategies: set[str]) -> None:
        """Log WARNING for each weight key that has no matching active strategy."""
        for name in self._weights:
            if name not in active_strategies:
                logger.warning(
                    "Capital weight key '%s' has no matching active strategy",
                    name,
                    extra=_STRATEGY_DOMAIN,
                )
