"""Operator position management — flatten and reduce commands.

Validates inputs, checks preconditions, delegates to
``ExecutionManager.submit_operator_command()``, and records
audit events.

Dependency constraints:
  - Imports from ``src/execution/execution`` (ExecutionManager, VirtualLedger,
    OrderResult) and ``src/execution/state`` (StatePersistence).
  - Does NOT import from ``src/gateway/``, ``src/backtest/``, or ``src/dashboard/``.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.const import ORPHAN_STRATEGY_NAME
from src.core.const import SYMBOL_PATTERN as _SYMBOL_PATTERN
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from pathlib import Path

    from src.execution.orders.execution import ExecutionManager, OrderResult, VirtualLedger
    from src.execution.state.state import StatePersistence


__all__: list[str] = ["CommandResult", "PositionCommandHandler"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag per product_requirements.md §3."""


@dataclass(frozen=True)
class CommandResult:
    """Immutable result from a flatten or reduce command.

    Maps directly to the JSON response for API endpoints and
    the stdout message for CLI handlers.

    Attributes:
        status: Outcome descriptor.  One of:
            - ``"submitted"`` — order sent through execution pipeline.
            - ``"rejected"`` — precondition failed (invalid input,
              strategy not found, duplicate in-flight, etc.).
            - ``"no_action"`` — position already flat.
            - ``"error"`` — unexpected failure.
        order_id: Parent order ID from the execution pipeline.
            ``None`` for non-submitted outcomes.
        reason: Human-readable reason for ``"rejected"`` and
            ``"error"`` outcomes.  ``None`` for ``"submitted"``
            and ``"no_action"``.
    """

    status: str
    order_id: int | None = None
    reason: str | None = None


class PositionCommandHandler:
    """Processes operator-initiated flatten and reduce commands.

    Constructor-injected dependencies.  No gateway interaction —
    delegates all order submission to ``ExecutionManager``.

    Parameters
    ----------
    execution_manager : ExecutionManager
        Submission pipeline with ``submit_operator_command()``.
    ledger : VirtualLedger
        In-memory position tracker for quantity lookups.
    state_persistence : StatePersistence
        Lifecycle state checks and risk event recording.
    audit_db_path : Path or None
        Path to the audit SQLite database.  When provided, enables
        the in-flight flatten duplicate check (step 5 of ``flatten()``).
        When ``None``, the duplicate check is skipped.
    """

    def __init__(
        self,
        execution_manager: ExecutionManager,
        ledger: VirtualLedger,
        state_persistence: StatePersistence,
        *,
        audit_db_path: Path | None = None,
    ) -> None:
        self._execution_manager: ExecutionManager = execution_manager
        self._ledger: VirtualLedger = ledger
        self._state_persistence: StatePersistence = state_persistence
        self._audit_db_path: Path | None = audit_db_path

    # ── Private helpers ──────────────────────────────────────────────────

    def _get_audit_conn(self) -> sqlite3.Connection:
        """Open an independent connection to the audit database with WAL pragmas.

        Raises
        ------
        sqlite3.Error
            If the database cannot be opened.
        """
        if self._audit_db_path is None:
            msg = "audit_db_path not configured"
            raise sqlite3.OperationalError(msg)
        from src.core.db import open_audit_connection

        return open_audit_connection(self._audit_db_path)

    def _has_inflight_flatten(self, strategy_name: str, symbol: str) -> bool:
        """Check if a flatten order is already in-flight for strategy+symbol.

        Queries the ``order_audit`` table for rows with status
        ``SUBMITTED`` or ``PARTIAL_FILL`` and ``rejection_reason``
        starting with ``operator_`` (set by ``flatten()`` after
        successful submission).

        Returns ``False`` when ``audit_db_path`` is ``None`` (check
        skipped) or on any database error (fail-open to avoid blocking
        the operator).
        """
        if self._audit_db_path is None:
            return False
        try:
            conn = self._get_audit_conn()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM order_audit "
                    "WHERE strategy_name = ? AND symbol = ? "
                    "AND status IN ('SUBMITTED', 'PARTIAL_FILL') "
                    "AND rejection_reason LIKE 'operator_%'",
                    (strategy_name, symbol),
                ).fetchone()
                return row is not None and row[0] > 0
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(
                "In-flight flatten check failed (proceeding): %s",
                exc,
                extra=_DOMAIN,
            )
            return False

    def _tag_audit_as_operator(
        self,
        order_id: int,
        tag: str,
    ) -> None:
        """Tag a submitted audit row's ``rejection_reason`` for in-flight detection.

        The ``rejection_reason`` column is repurposed as a tagging
        mechanism for operator-initiated orders.  A successfully
        submitted order normally has ``rejection_reason = NULL``;
        setting it to ``operator_<source>_flatten_command`` enables
        ``_has_inflight_flatten()`` to detect duplicates.

        Best-effort — logs WARNING and continues on failure.
        """
        if self._audit_db_path is None:
            return
        try:
            conn = self._get_audit_conn()
            try:
                conn.execute(
                    "UPDATE order_audit SET rejection_reason = ? WHERE order_id = ?",
                    (tag, order_id),
                )
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to tag audit row %d as operator command: %s",
                order_id,
                exc,
                extra=_DOMAIN,
            )

    def _write_risk_event_best_effort(
        self,
        strategy_name: str,
        symbol: str,
        reason: str,
    ) -> None:
        """Record a risk event via ``StatePersistence``.  Best-effort.

        Catches all exceptions and logs WARNING — the flatten/reduce
        flow must proceed regardless.
        """
        try:
            self._state_persistence.write_risk_event(
                strategy_name=strategy_name,
                symbol=symbol,
                event_type="graceful_pause",
                reason=reason,
            )
        except Exception as exc:  # Best-effort audit write (see friction log entry Feature 4.5)
            logger.warning(
                "Risk event write failed (proceeding): strategy=%s symbol=%s reason=%s error=%s",
                strategy_name,
                symbol,
                reason,
                exc,
                extra=_DOMAIN,
            )

    @staticmethod
    def _map_order_result(order_result: OrderResult) -> CommandResult:
        """Map an ``OrderResult`` from the execution pipeline to a ``CommandResult``."""
        if order_result.status == "submitted":
            return CommandResult(
                status="submitted",
                order_id=order_result.order_id,
            )
        if order_result.status in ("rejected", "validation_error"):
            return CommandResult(
                status="rejected",
                reason=order_result.rejection_reason,
            )
        if order_result.status in ("no_action", "no_delta"):
            return CommandResult(status="no_action")
        # Any other status (aborted_kill_switch, submit_failed, audit_write_failed, etc.)
        return CommandResult(
            status="error",
            reason=order_result.rejection_reason or order_result.status,
        )

    def _state_of(self, strategy_name: str) -> str:
        """The state of a strategy. Positions without one can be closed and reduced too. Raises ``KeyError``."""
        if strategy_name == ORPHAN_STRATEGY_NAME:
            return "active"
        return self._state_persistence.get_state(strategy_name)

    # ── Public API ───────────────────────────────────────────────────────

    async def flatten(
        self,
        strategy_name: str,
        symbol: str,
        *,
        source: str = "cli",
    ) -> CommandResult:
        """Flatten a strategy's position in a symbol to zero.

        Parameters
        ----------
        strategy_name
            Target strategy name.
        symbol
            Instrument ticker to flatten.
        source
            Origin of the command (``"cli"`` or ``"api"``).

        Returns
        -------
        CommandResult
            Outcome of the flatten operation.
        """
        # Step 1: Validate symbol
        if not _SYMBOL_PATTERN.match(symbol):
            reason = f"invalid_symbol: {symbol!r}"
            logger.warning("Flatten rejected: %s", reason, extra=_DOMAIN)
            return CommandResult(status="rejected", reason=reason)

        # Step 2: Verify strategy exists
        try:
            self._state_of(strategy_name)
        except KeyError:
            reason = "strategy_not_found"
            logger.warning(
                "Flatten rejected: strategy=%s %s",
                strategy_name,
                reason,
                extra=_DOMAIN,
            )
            return CommandResult(status="rejected", reason=reason)

        # Step 3: Look up position
        position = self._ledger.get_position(strategy_name, symbol)

        # Step 4: No-op for flat positions
        if position.quantity == Decimal("0"):
            logger.info(
                "Flatten no-action: strategy=%s symbol=%s (already flat)",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return CommandResult(status="no_action")

        # Step 5: Check for in-flight flatten
        if self._has_inflight_flatten(strategy_name, symbol):
            reason = "flatten_already_in_flight"
            logger.warning(
                "Flatten rejected: strategy=%s symbol=%s %s",
                strategy_name,
                symbol,
                reason,
                extra=_DOMAIN,
            )
            return CommandResult(status="rejected", reason=reason)

        # Step 6: Record risk event (best-effort)
        self._write_risk_event_best_effort(
            strategy_name,
            symbol,
            f"operator_{source}_flatten_command",
        )

        # Step 7: Submit flatten order
        order_result: OrderResult = await self._execution_manager.submit_operator_command(
            strategy_name=strategy_name,
            symbol=symbol,
            target_quantity=Decimal("0"),
            current_side=position.side,
            source=source,
        )

        # Tag audit row for in-flight detection on subsequent calls
        if order_result.status == "submitted" and order_result.order_id is not None:
            self._tag_audit_as_operator(
                order_result.order_id,
                f"operator_{source}_flatten_command",
            )

        # Step 8: Map and return
        result = self._map_order_result(order_result)
        logger.info(
            "Flatten result: strategy=%s symbol=%s status=%s order_id=%s",
            strategy_name,
            symbol,
            result.status,
            result.order_id,
            extra=_DOMAIN,
        )
        return result

    async def reduce(  # noqa: PLR0911
        self,
        strategy_name: str,
        symbol: str,
        quantity: float,
        *,
        source: str = "cli",
    ) -> CommandResult:
        """Reduce a strategy's position by *quantity* units.

        Parameters
        ----------
        strategy_name
            Target strategy name.
        symbol
            Instrument ticker to reduce.
        quantity
            Number of units to reduce (must be positive and finite).
        source
            Origin of the command (``"cli"`` or ``"api"``).

        Returns
        -------
        CommandResult
            Outcome of the reduce operation.
        """
        # Step 1: Validate symbol
        if not _SYMBOL_PATTERN.match(symbol):
            reason = f"invalid_symbol: {symbol!r}"
            logger.warning("Reduce rejected: %s", reason, extra=_DOMAIN)
            return CommandResult(status="rejected", reason=reason)

        # Step 2: Validate quantity
        if not isinstance(quantity, int | float) or not math.isfinite(quantity) or quantity <= 0:
            reason = f"invalid_quantity: {quantity!r} (must be positive and finite)"
            logger.warning("Reduce rejected: %s", reason, extra=_DOMAIN)
            return CommandResult(status="rejected", reason=reason)

        # Step 3: Verify strategy exists and is in active or paused state
        try:
            state = self._state_of(strategy_name)
        except KeyError:
            reason = "strategy_not_found"
            logger.warning(
                "Reduce rejected: strategy=%s %s",
                strategy_name,
                reason,
                extra=_DOMAIN,
            )
            return CommandResult(status="rejected", reason=reason)

        if state not in ("active", "paused"):
            reason = f"invalid_state: strategy is '{state}' (must be 'active' or 'paused')"
            logger.warning(
                "Reduce rejected: strategy=%s %s",
                strategy_name,
                reason,
                extra=_DOMAIN,
            )
            return CommandResult(status="rejected", reason=reason)

        # Step 4: Look up position
        position = self._ledger.get_position(strategy_name, symbol)

        if position.side == "FLAT":
            reason = "no_position"
            logger.warning(
                "Reduce rejected: strategy=%s symbol=%s %s",
                strategy_name,
                symbol,
                reason,
                extra=_DOMAIN,
            )
            return CommandResult(status="rejected", reason=reason)

        # Step 5: Validate quantity against position size
        qty_decimal = to_execution_decimal(quantity)
        abs_position = abs(position.quantity)
        if qty_decimal > abs_position:
            reason = f"exceeds_position: requested={qty_decimal}, current={abs_position}"
            logger.warning(
                "Reduce rejected: strategy=%s symbol=%s %s",
                strategy_name,
                symbol,
                reason,
                extra=_DOMAIN,
            )
            return CommandResult(status="rejected", reason=reason)

        # Step 6: Compute target quantity
        target_quantity = abs_position - qty_decimal

        # Step 7: Record risk event (best-effort)
        self._write_risk_event_best_effort(
            strategy_name,
            symbol,
            f"operator_{source}_reduce_command",
        )

        # Step 8: Submit reduce order
        order_result: OrderResult = await self._execution_manager.submit_operator_command(
            strategy_name=strategy_name,
            symbol=symbol,
            target_quantity=target_quantity,
            current_side=position.side,
            source=source,
        )

        # Step 9: Map and return
        result = self._map_order_result(order_result)
        logger.info(
            "Reduce result: strategy=%s symbol=%s qty=%s status=%s order_id=%s",
            strategy_name,
            symbol,
            quantity,
            result.status,
            result.order_id,
            extra=_DOMAIN,
        )
        return result
