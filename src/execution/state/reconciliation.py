"""Boot reconciliation gate — verifies virtual ledger vs broker reality.

Executes on every ``live.py`` startup before any strategy can activate,
generate signals, or submit orders.  Compares positions, orders, and
downtime events between the in-memory ``VirtualLedger`` and IBKR.

Creates one class (``BootReconciler``), one enum (``ReconciliationResult``),
and internal helper dataclasses used only within this module.

Dependency constraints:
  - Imports from ``src/execution/execution`` (VirtualLedger, VirtualPosition).
  - Imports from ``src/execution/state`` (StatePersistence).
  - Imports from ``src/core/`` (context, config, precision, errors, const).
  - Does NOT import from ``src/backtest/`` or ``src/gateway/`` internals
    (interacts with ``IBKRGateway`` via its public async methods only).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.const import ORPHAN_STRATEGY_NAME
from src.core.errors import IBKRConnectionError, StateError, StateTransitionError
from src.core.precision import to_execution_decimal
from src.execution.state._position_utils import (
    build_contract_identity,
    compute_net_virtual_positions,
    validate_position_event,
)


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.context import LiveContext
    from src.execution.orders.execution import VirtualLedger
    from src.execution.state.state import StatePersistence


logger = logging.getLogger(__name__)

__all__: list[str] = ["BootReconciler", "ReconciliationResult"]

_DOMAIN_ORDER: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag for order/position reconciliation operations."""

_DOMAIN_CORE: dict[str, str] = {"domain": "[SYSTEM.CORE]"}
"""Logging domain tag for system-level reconciliation operations."""

_DOMAIN_STRATEGY: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
"""Logging domain tag for strategy lifecycle operations during reconciliation."""


# ── ReconciliationResult Enum ─────────────────────────────────────────────────


class ReconciliationResult(enum.Enum):
    """Outcome of the boot reconciliation gate.

    ``PASSED``: all positions and orders match — no discrepancies.
    ``ADOPTED``: discrepancies found and resolved via auto-adopt policy.
    ``FAILED``: unresolvable discrepancy or halt_and_alert policy active.
    """

    PASSED = "PASSED"
    ADOPTED = "ADOPTED"
    FAILED = "FAILED"


# ── Internal Helper Dataclasses ───────────────────────────────────────────────


@dataclass(frozen=True)
class _UnmatchedOrder:
    """A local audit record with no matching open order on the broker."""

    order_id: int
    perm_id: int
    strategy_name: str
    symbol: str
    status: str
    filled_qty: float
    remaining_qty: float


@dataclass(frozen=True)
class _PositionDiscrepancy:
    """A mismatch between virtual and physical position quantities."""

    contract_identity: tuple[str, str, str, str]
    virtual_qty: Decimal
    physical_qty: Decimal
    delta: Decimal
    discrepancy_type: str  # "broker_extra" | "virtual_extra" | "quantity_mismatch"


# ══════════════════════════════════════════════════════════════════════════════
# BootReconciler
# ══════════════════════════════════════════════════════════════════════════════


class BootReconciler:
    """Mandatory startup gate that reconciles virtual state vs broker reality.

    Composition only — no inheritance.  All external dependencies are
    constructor-injected for testability.

    Parameters
    ----------
    context : LiveContext
        Shared infrastructure container (config, paths).
    gateway : Any
        ``IBKRGateway`` instance (duck-typed via public async methods).
    ledger : VirtualLedger
        In-memory position tracker (shared with ``ExecutionManager``).
    state_persistence : StatePersistence
        SQLite adapter for ``live_state.sqlite``.
    execution_manager : Any
        ``ExecutionManager`` instance (for ``mark_burned_orders()`` and
        audit DB reads).
    notifier : Any or None
        Optional notification sender (Telegram, Feature 6.1).
    kill_switch_event : asyncio.Event or None
        Checked at each major step — abort if set.
    request_timeout_sec : float
        Timeout for each IBKR request (``reqPositions``, etc.).
    position_grace_period_sec : float
        Grace period after ``position_end`` for late-arriving events.
    """

    def __init__(  # noqa: PLR0913
        self,
        context: LiveContext,
        gateway: Any,
        ledger: VirtualLedger,
        state_persistence: StatePersistence,
        execution_manager: Any,
        notifier: Any | None = None,
        kill_switch_event: asyncio.Event | None = None,
        *,
        request_timeout_sec: float = 30.0,
        position_grace_period_sec: float = 5.0,
    ) -> None:
        self._context = context
        self._config = context.config
        self._gateway = gateway
        self._ledger = ledger
        self._state_persistence = state_persistence
        self._execution_manager = execution_manager
        self._notifier = notifier
        self._kill_switch_event = kill_switch_event

        # Extract commonly-used config values
        self._reconciliation_policy: str = self._config.risk.reconciliation_policy
        self._audit_db_path: Path | None = context.audit_db_path
        self._trading_mode: str = self._config.ibkr.trading_mode

        # Timeout configuration
        self._request_timeout_sec = request_timeout_sec
        self._position_grace_period_sec = position_grace_period_sec

        # Temporary consumer queue for gateway events during reconciliation
        self._consumer_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._consumer_registered: bool = False

        # Physical positions cache (populated by _reconcile_positions, read by _verify_after_adoption)
        self._last_physical_positions: dict[tuple[str, str, str, str], Decimal] = {}

    # ── Audit DB Access ──────────────────────────────────────────────────

    def _get_audit_conn(self) -> sqlite3.Connection:
        """Open an independent audit DB connection with WAL + synchronous=NORMAL.

        Independent from ``ExecutionManager``'s cached connection for
        testability and to avoid shared-connection threading issues.

        Raises
        ------
        sqlite3.OperationalError
            If ``audit_db_path`` is not configured or connection fails.
        """
        if self._audit_db_path is None:
            msg = "audit_db_path is not configured"
            raise sqlite3.OperationalError(msg)
        from src.core.db import open_audit_connection

        return open_audit_connection(self._audit_db_path)

    # ── Kill Switch Guard ────────────────────────────────────────────────

    def _check_kill_switch(self) -> None:
        """Abort reconciliation if the kill switch has been activated.

        Logs CRITICAL, writes incident journal, sets phase to ``crashed``,
        and raises ``SystemExit(1)``.
        """
        if self._kill_switch_event is not None and self._kill_switch_event.is_set():
            logger.critical(
                "Kill switch activated during boot reconciliation — aborting",
                extra=_DOMAIN_CORE,
            )
            self._write_reconciliation_incident(
                event_type="kill_switch_during_reconciliation",
                details={"trading_mode": self._trading_mode},
            )
            with contextlib.suppress(StateTransitionError, sqlite3.Error):
                self._state_persistence.update_phase("crashed")
            raise SystemExit(1)

    # ── Crash Detection ──────────────────────────────────────────────────

    def _detect_previous_crash(self) -> None:
        """Detect whether the previous session crashed.

        Reads ``session_state`` from the database.  If ``session_dirty=1``
        and ``phase != 'stopped'``, classifies as a prior crash — unless
        the recorded PID is still running (stale dirty flag from a
        concurrent process).

        On crash detection: writes incident journal, logs CRITICAL,
        sends notification.
        """
        ss = self._state_persistence.get_session_state()
        if ss is None:
            logger.info("No previous session state found (first boot)", extra=_DOMAIN_CORE)
            return

        session_dirty = ss.get("session_dirty", 0)
        phase = ss.get("phase", "stopped")

        if session_dirty != 1 or phase == "stopped":
            logger.info(
                "Previous session exited cleanly (dirty=%s, phase=%s)",
                session_dirty,
                phase,
                extra=_DOMAIN_CORE,
            )
            return

        # Dirty + non-stopped — potential crash
        previous_pid = ss.get("pid")
        if previous_pid is not None and self._is_pid_alive(int(previous_pid)):
            logger.warning(
                "Previous process (PID %d) still running — not classifying as crash",
                previous_pid,
                extra=_DOMAIN_CORE,
            )
            return

        # Confirmed crash
        crash_details = {
            "previous_phase": phase,
            "previous_pid": previous_pid,
            "process_start_time": ss.get("process_start_time"),
            "last_heartbeat_time": ss.get("last_heartbeat_time"),
            "active_strategies": ss.get("active_strategies", "[]"),
            "trading_mode": ss.get("trading_mode", self._trading_mode),
        }
        logger.critical(
            "Previous session crashed: phase=%s pid=%s last_heartbeat=%s",
            phase,
            previous_pid,
            ss.get("last_heartbeat_time"),
            extra=_DOMAIN_CORE,
        )
        self._write_reconciliation_incident(
            event_type="crash_detected",
            details=crash_details,
        )
        self._notify_sync(
            f"Boot reconciliation: prior crash detected (phase={phase}, pid={previous_pid})",
            severity="CRITICAL",
        )

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        """Check whether a process with the given PID is still running.

        Cross-platform:
        - Linux/macOS: ``os.kill(pid, 0)`` — signal 0 tests existence.
        - Windows: ``ctypes.windll.kernel32.OpenProcess()`` with
          ``PROCESS_QUERY_LIMITED_INFORMATION``.

        Returns ``True`` if the process exists, ``False`` otherwise.
        """
        if sys.platform == "win32":
            import ctypes  # Lazy import: ctypes banned at module level (TID251)

            process_query_limited_information = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[union-attr]
                process_query_limited_information, False, pid
            )
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[union-attr]
                return True
            return False

        # POSIX: signal 0 tests existence without actually sending a signal
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # Process exists but we lack permission to signal it
            return True
        return True

    # ── Event Collection ─────────────────────────────────────────────────

    async def _collect_events(
        self,
        end_event_type: str,
        *,
        grace_period_sec: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Collect gateway events until the terminal event is received.

        Parameters
        ----------
        end_event_type : str
            Event type that signals collection is complete (e.g.
            ``"position_end"``, ``"open_order_end"``).
        grace_period_sec : float
            After receiving the end event, continue draining the queue
            for this many seconds to catch late-arriving events.

        Returns
        -------
        list[dict[str, Any]]
            All collected events (including the terminal event).

        Raises
        ------
        TimeoutError
            If the terminal event is not received within
            ``self._request_timeout_sec``.
        """
        collected: list[dict[str, Any]] = []

        async def _drain() -> list[dict[str, Any]]:
            while True:
                event = await self._consumer_queue.get()
                collected.append(event)
                if event.get("type") == end_event_type:
                    break
            return collected

        await asyncio.wait_for(_drain(), timeout=self._request_timeout_sec)

        # Grace period: drain any late-arriving events
        if grace_period_sec > 0.0:
            deadline = asyncio.get_event_loop().time() + grace_period_sec
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    break
                try:
                    event = await asyncio.wait_for(
                        self._consumer_queue.get(),
                        timeout=remaining,
                    )
                    collected.append(event)
                except TimeoutError:
                    break

        return collected

    # ── Event Validation ─────────────────────────────────────────────────

    def _validate_position_event(self, event: dict[str, Any]) -> bool:
        """Validate a position event at the reconciliation trust boundary.

        Returns ``True`` if valid, ``False`` (with WARNING log) if not.

        Delegates to ``_position_utils.validate_position_event()``.
        """
        return validate_position_event(event)

    def _validate_open_order_event(self, event: dict[str, Any]) -> bool:
        """Validate an open_order event at the reconciliation trust boundary.

        Returns ``True`` if valid, ``False`` (with WARNING log) if not.
        """
        try:
            if not isinstance(event.get("order_id"), int):
                raise ValueError("missing or invalid 'order_id' (must be int)")
            contract = event.get("contract")
            if not isinstance(contract, dict):
                raise ValueError("missing or invalid 'contract' dict")
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Invalid open_order event skipped: %s — event=%s",
                exc,
                event,
                extra=_DOMAIN_ORDER,
            )
            return False
        return True

    def _validate_exec_details_event(self, event: dict[str, Any]) -> bool:
        """Validate an exec_details event at the reconciliation trust boundary.

        Returns ``True`` if valid, ``False`` (with WARNING log) if not.
        """
        try:
            if not isinstance(event.get("perm_id"), int):
                raise ValueError("missing or invalid 'perm_id' (must be int)")
            shares = event.get("shares")
            if not isinstance(shares, int | float):
                raise ValueError("missing or invalid 'shares' (must be numeric)")
            price = event.get("price")
            if not isinstance(price, int | float):
                raise ValueError("missing or invalid 'price' (must be numeric)")
            if not isinstance(event.get("side"), str):
                raise ValueError("missing or invalid 'side' (must be str)")
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Invalid exec_details event skipped: %s — event=%s",
                exc,
                event,
                extra=_DOMAIN_ORDER,
            )
            return False
        return True

    # ── Contract Identity & Position Aggregation ─────────────────────────

    @staticmethod
    def _build_contract_identity(contract_dict: dict[str, Any]) -> tuple[str, str, str, str]:
        """Extract the contract identity tuple from a gateway contract dict.

        Returns ``(symbol, secType, exchange, currency)``.

        Delegates to ``_position_utils.build_contract_identity()``.
        """
        return build_contract_identity(contract_dict)

    def _compute_net_virtual_positions(
        self,
        physical_identity_map: dict[str, tuple[str, str, str, str]] | None = None,
    ) -> dict[tuple[str, str, str, str], Decimal]:
        """Compute net virtual position per contract identity.

        Delegates to ``_position_utils.compute_net_virtual_positions()``.
        Handles the BootReconciler-specific fallback to
        ``_last_physical_positions`` when no *physical_identity_map*
        is provided (e.g., ``_verify_after_adoption()``).

        Parameters
        ----------
        physical_identity_map : dict[str, tuple] or None
            Mapping of symbol → full contract identity tuple, built
            from the broker's ``reqPositions()`` response.  When
            ``None``, the method builds the map from
            ``_last_physical_positions`` (cached during reconciliation).

        Returns
        -------
        dict[tuple[str, str, str, str], Decimal]
            Mapping of contract identity → net quantity (algebraic sum
            across all strategies).
        """
        # Build symbol→identity lookup from cached physical data if not provided
        if physical_identity_map is None:
            physical_identity_map = {}
            for identity in getattr(self, "_last_physical_positions", {}):
                symbol = identity[0]
                if symbol not in physical_identity_map:
                    physical_identity_map[symbol] = identity

        return compute_net_virtual_positions(self._ledger, physical_identity_map)

    # ── Orphaned Universe Strategy Detection ────────────────────────────

    def _detect_orphaned_universe_strategies(self) -> list[str]:
        """Detect strategies with positions in the ledger but absent from config.

        Compares all strategy names with non-zero positions in the virtual
        ledger against the union of ``config.execution.strategies`` and
        ``config.execution.universe_strategies``.  Any strategy name
        present in the ledger but absent from both config lists is
        classified as orphaned.

        This is **informational only** — orphaned positions are NOT
        auto-flattened and do NOT block reconciliation.  A WARNING log
        is emitted per orphaned strategy so the operator is aware of
        leftover positions from deactivated or removed strategies.

        Returns
        -------
        list[str]
            Names of orphaned strategies (empty if none detected).
        """
        configured_names: set[str] = set(self._config.execution.strategies) | set(
            self._config.execution.universe_strategies
        )

        all_positions = self._ledger.get_all_positions()
        orphaned: list[str] = []

        for strategy_name, symbol_positions in all_positions.items():
            # Sum non-zero quantities across symbols for this strategy
            total_qty = Decimal("0")
            symbol_count = 0
            for position in symbol_positions.values():
                if position.quantity != Decimal("0"):
                    total_qty += position.quantity
                    symbol_count += 1

            if symbol_count == 0:
                continue

            if strategy_name not in configured_names:
                orphaned.append(strategy_name)
                logger.warning(
                    "Orphaned universe strategy detected: name=%s symbols=%d total_qty=%s "
                    "(positions exist but strategy not in config)",
                    strategy_name,
                    symbol_count,
                    total_qty,
                    extra=_DOMAIN_STRATEGY,
                )

        return orphaned

    # ── Order Reconciliation (Layer 4) ───────────────────────────────────

    async def _reconcile_orders(self) -> list[_UnmatchedOrder]:
        """Match local audit records against broker-reported open orders.

        Steps:
        1. Burn ``PENDING_SUBMIT`` orders with no ``perm_id``.
        2. Request open orders from the broker.
        3. Match local ``SUBMITTED``/``PARTIAL_FILL`` records by ``perm_id``.
        4. Update matched records, collect unmatched for fill recovery.
        5. Log unknown broker orders.

        Returns
        -------
        list[_UnmatchedOrder]
            Local records with no matching broker order (candidates
            for downtime fill recovery).
        """
        self._execution_manager.mark_burned_orders()

        self._check_kill_switch()
        await self._gateway.request_open_orders()
        events = await self._collect_events("open_order_end")

        broker_orders, broker_by_perm_id = self._parse_broker_orders(events)

        local_records = self._query_active_audit_records()

        matched_perm_ids, unmatched = self._match_orders_by_perm_id(
            local_records,
            broker_by_perm_id,
        )

        self._log_unknown_broker_orders(broker_by_perm_id, matched_perm_ids)

        return unmatched

    def _parse_broker_orders(
        self,
        events: list[dict[str, Any]],
    ) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
        """Parse open_order and order_status events from broker response.

        Returns (broker_orders_by_order_id, broker_orders_by_perm_id).
        """
        broker_orders: dict[int, dict[str, Any]] = {}
        order_statuses: dict[int, dict[str, Any]] = {}
        for ev in events:
            if ev.get("type") == "open_order":
                if self._validate_open_order_event(ev):
                    broker_orders[ev.get("order_id", 0)] = ev
            elif ev.get("type") == "order_status":
                order_statuses[ev.get("order_id", 0)] = ev

        broker_by_perm_id: dict[int, dict[str, Any]] = {}
        for order_id, status_ev in order_statuses.items():
            perm_id = status_ev.get("perm_id")
            if perm_id is not None and perm_id != 0:
                broker_by_perm_id[perm_id] = {
                    **broker_orders.get(order_id, {}),
                    **status_ev,
                }

        return broker_orders, broker_by_perm_id

    def _query_active_audit_records(self) -> list[tuple[Any, ...]]:
        """Query the audit DB for SUBMITTED/PARTIAL_FILL order records."""
        conn = self._get_audit_conn()
        try:
            cursor = conn.execute(
                "SELECT order_id, perm_id, strategy_name, symbol, status, "
                "filled_qty, remaining_qty, avg_fill_price "
                "FROM order_audit WHERE status IN ('SUBMITTED', 'PARTIAL_FILL')"
            )
            return cursor.fetchall()
        finally:
            conn.close()

    def _match_orders_by_perm_id(
        self,
        local_records: list[tuple[Any, ...]],
        broker_by_perm_id: dict[int, dict[str, Any]],
    ) -> tuple[set[int], list[_UnmatchedOrder]]:
        """Match local records against broker by PermId.

        Returns (matched_perm_ids, unmatched_orders).
        """
        matched_perm_ids: set[int] = set()
        unmatched: list[_UnmatchedOrder] = []

        for row in local_records:
            (order_id, perm_id, strategy_name, symbol, status, filled_qty, remaining_qty, avg_fill_price) = row

            if perm_id is not None and perm_id in broker_by_perm_id:
                matched_perm_ids.add(perm_id)
                broker_ev = broker_by_perm_id[perm_id]
                self._update_audit_from_broker(
                    order_id=order_id,
                    broker_filled=broker_ev.get("filled", filled_qty),
                    broker_remaining=broker_ev.get("remaining", remaining_qty),
                    broker_avg_price=broker_ev.get("avg_fill_price", avg_fill_price),
                    broker_status=broker_ev.get("status", status),
                )
            else:
                unmatched.append(
                    _UnmatchedOrder(
                        order_id=order_id,
                        perm_id=perm_id or 0,
                        strategy_name=strategy_name or "",
                        symbol=symbol or "",
                        status=status or "",
                        filled_qty=filled_qty or 0.0,
                        remaining_qty=remaining_qty or 0.0,
                    )
                )

        return matched_perm_ids, unmatched

    def _log_unknown_broker_orders(
        self,
        broker_by_perm_id: dict[int, dict[str, Any]],
        matched_perm_ids: set[int],
    ) -> None:
        """Log broker orders that have no matching local audit record."""
        for perm_id, broker_ev in broker_by_perm_id.items():
            if perm_id not in matched_perm_ids:
                contract = broker_ev.get("contract", {})
                symbol = contract.get("symbol", "unknown") if isinstance(contract, dict) else "unknown"
                logger.critical(
                    "Unknown order on exchange: perm_id=%d symbol=%s — no matching local audit record",
                    perm_id,
                    symbol,
                    extra=_DOMAIN_ORDER,
                )
                self._write_reconciliation_incident(
                    event_type="unknown_broker_order",
                    details={
                        "perm_id": perm_id,
                        "symbol": symbol,
                        "policy": self._reconciliation_policy,
                    },
                )
                if self._reconciliation_policy == "halt_and_alert":
                    self._notify_sync(
                        f"Unknown order on exchange: perm_id={perm_id} symbol={symbol}",
                        severity="CRITICAL",
                    )

    def _update_audit_from_broker(
        self,
        *,
        order_id: int,
        broker_filled: float,
        broker_remaining: float,
        broker_avg_price: float,
        broker_status: str,
    ) -> None:
        """Update a local audit record with broker-reported state."""
        conn = self._get_audit_conn()
        try:
            now_iso = datetime.now(UTC).isoformat()
            status_map = {
                "Filled": "FILLED",
                "Cancelled": "CANCELLED",
                "Inactive": "CANCELLED",
            }
            internal_status = status_map.get(broker_status, "SUBMITTED")
            conn.execute(
                "UPDATE order_audit SET filled_qty = ?, remaining_qty = ?, "
                "avg_fill_price = ?, status = ?, last_updated_at = ? "
                "WHERE order_id = ?",
                (broker_filled, broker_remaining, broker_avg_price, internal_status, now_iso, order_id),
            )
            conn.commit()
            logger.info(
                "Order audit updated from broker: order_id=%d status=%s filled=%s remaining=%s",
                order_id,
                internal_status,
                broker_filled,
                broker_remaining,
                extra=_DOMAIN_ORDER,
            )
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to update audit record for order_id=%d: %s",
                order_id,
                exc,
                extra=_DOMAIN_ORDER,
            )
        finally:
            conn.close()

    # ── Downtime Fill Recovery (Layer 4) ─────────────────────────────────

    async def _recover_downtime_fills(
        self,
        unmatched: list[_UnmatchedOrder],
    ) -> None:
        """Attempt to recover fills that occurred during downtime.

        Requests execution reports from the broker, matches them against
        unmatched local orders by ``PermId``, and applies recovered
        fills to the virtual ledger.

        Parameters
        ----------
        unmatched : list[_UnmatchedOrder]
            Orders from ``_reconcile_orders()`` that had no matching
            open order on the broker.
        """
        if not unmatched:
            logger.info("No unmatched orders — skipping downtime fill recovery", extra=_DOMAIN_ORDER)
            return

        unmatched_by_perm_id: dict[int, _UnmatchedOrder] = {u.perm_id: u for u in unmatched if u.perm_id != 0}

        last_heartbeat = self._resolve_heartbeat_time()

        self._check_kill_switch()
        exec_events, commission_reports = await self._request_and_parse_executions(last_heartbeat)

        fills_by_perm_id = self._group_fills_by_perm_id(exec_events)

        recovered_perm_ids = self._apply_all_recovered_fills(
            fills_by_perm_id,
            unmatched_by_perm_id,
            commission_reports,
        )

        remaining = [u for u in unmatched if u.perm_id not in recovered_perm_ids]
        self._mark_unresolvable(remaining)

    def _resolve_heartbeat_time(self) -> str:
        """Resolve the last heartbeat time for execution filter."""
        ss = self._state_persistence.get_session_state()
        if ss is None:
            return ""
        raw_time = ss.get("last_heartbeat_time", "")
        if not raw_time:
            return ""
        try:
            dt = datetime.fromisoformat(str(raw_time))
            return dt.strftime("%Y%m%d-%H:%M:%S")
        except (ValueError, TypeError):
            return ""

    async def _request_and_parse_executions(
        self,
        last_heartbeat: str,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """Request execution reports from broker and parse results.

        Returns (exec_detail_events, commission_reports_by_exec_id).

        Raises
        ------
        TimeoutError
            Propagated if the caller needs to handle unresolvable orders.
        """
        req_id = self._context.request_id_dispenser.next()

        from ibapi.execution import ExecutionFilter

        exec_filter = ExecutionFilter()
        exec_filter.time = last_heartbeat

        await self._gateway.request_executions(req_id=req_id, exec_filter=exec_filter)
        events = await self._collect_events("exec_details_end")

        exec_events: list[dict[str, Any]] = []
        commission_reports: dict[str, dict[str, Any]] = {}
        for ev in events:
            if ev.get("type") == "exec_details" and self._validate_exec_details_event(ev):
                exec_events.append(ev)
            elif ev.get("type") == "commission_report":
                exec_id = ev.get("exec_id", "")
                if exec_id:
                    commission_reports[exec_id] = ev

        return exec_events, commission_reports

    @staticmethod
    def _group_fills_by_perm_id(
        exec_events: list[dict[str, Any]],
    ) -> dict[int, list[dict[str, Any]]]:
        """Group execution events by PermId for sequential application."""
        fills_by_perm_id: dict[int, list[dict[str, Any]]] = {}
        for ev in exec_events:
            perm_id = ev.get("perm_id", 0)
            if perm_id not in fills_by_perm_id:
                fills_by_perm_id[perm_id] = []
            fills_by_perm_id[perm_id].append(ev)
        return fills_by_perm_id

    def _apply_all_recovered_fills(
        self,
        fills_by_perm_id: dict[int, list[dict[str, Any]]],
        unmatched_by_perm_id: dict[int, _UnmatchedOrder],
        commission_reports: dict[str, dict[str, Any]],
    ) -> set[int]:
        """Apply recovered fills for all matched PermIds.

        Returns the set of PermIds that were successfully recovered.
        """
        recovered_perm_ids: set[int] = set()
        for perm_id, fills in fills_by_perm_id.items():
            if perm_id not in unmatched_by_perm_id:
                logger.warning(
                    "Execution report for unknown PermId=%d — not in unmatched set, ignoring",
                    perm_id,
                    extra=_DOMAIN_ORDER,
                )
                continue

            order_info = unmatched_by_perm_id[perm_id]
            recovered_perm_ids.add(perm_id)

            for fill_ev in fills:
                self._apply_recovered_fill(order_info, fill_ev, commission_reports)

        return recovered_perm_ids

    def _apply_recovered_fill(
        self,
        order_info: _UnmatchedOrder,
        fill_ev: dict[str, Any],
        commission_reports: dict[str, dict[str, Any]],
    ) -> None:
        """Apply a single recovered fill to the virtual ledger and persist."""
        shares = fill_ev.get("shares", 0.0)
        price = fill_ev.get("price", 0.0)
        side = fill_ev.get("side", "")
        exec_id = fill_ev.get("exec_id", "")
        perm_id = fill_ev.get("perm_id", 0)

        fill_qty_decimal = to_execution_decimal(shares)
        if side in ("SLD", "SELL"):
            fill_qty_decimal = -fill_qty_decimal

        fill_price_decimal = to_execution_decimal(price)
        now = datetime.now(UTC)

        updated_position = self._ledger.on_fill(
            strategy_name=order_info.strategy_name,
            symbol=order_info.symbol,
            fill_qty=fill_qty_decimal,
            fill_price=fill_price_decimal,
            perm_id=perm_id,
            timestamp=now,
        )

        commission = Decimal("0")
        realized_pnl_delta = Decimal("0")
        cr = commission_reports.get(exec_id)
        if cr is not None:
            commission = to_execution_decimal(cr.get("commission", 0.0))
            realized_pnl_delta = to_execution_decimal(cr.get("realized_pnl", 0.0))
        else:
            logger.debug(
                "No commission report for exec_id=%s — using zero commission",
                exec_id,
                extra=_DOMAIN_ORDER,
            )

        trade_side = "SELL" if fill_qty_decimal < Decimal("0") else "BUY"
        try:
            self._state_persistence.persist_fill(
                updated_position,
                trade_time=now,
                side=trade_side,
                fill_qty=fill_qty_decimal,
                fill_price=fill_price_decimal,
                perm_id=perm_id,
                commission=commission,
                realized_pnl_delta=realized_pnl_delta,
            )
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Failed to persist recovered fill for strategy=%s symbol=%s perm_id=%d: %s",
                order_info.strategy_name,
                order_info.symbol,
                perm_id,
                exc,
                extra=_DOMAIN_ORDER,
            )

        self._update_audit_for_fill(order_info, perm_id, shares, price)

        logger.info(
            "Recovered downtime fill: strategy=%s symbol=%s perm_id=%d qty=%s price=%s side=%s",
            order_info.strategy_name,
            order_info.symbol,
            perm_id,
            fill_qty_decimal,
            fill_price_decimal,
            trade_side,
            extra=_DOMAIN_ORDER,
        )

    def _update_audit_for_fill(
        self,
        order_info: _UnmatchedOrder,
        perm_id: int,
        shares: float,
        price: float,
    ) -> None:
        """Update audit record after a recovered fill."""
        conn = self._get_audit_conn()
        try:
            now_iso = datetime.now(UTC).isoformat()
            conn.execute(
                "UPDATE order_audit SET status = 'FILLED', filled_qty = ?, "
                "remaining_qty = 0, avg_fill_price = ?, last_updated_at = ? "
                "WHERE order_id = ? OR perm_id = ?",
                (float(shares), float(price), now_iso, order_info.order_id, perm_id),
            )
            conn.commit()
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to update audit for recovered fill order_id=%d: %s",
                order_info.order_id,
                exc,
                extra=_DOMAIN_ORDER,
            )
        finally:
            conn.close()

    def _mark_unresolvable(self, orders: list[_UnmatchedOrder]) -> None:
        """Mark unrecovered orders as CANCELLED in the audit DB."""
        if not orders:
            return

        conn = self._get_audit_conn()
        try:
            now_iso = datetime.now(UTC).isoformat()
            for order in orders:
                conn.execute(
                    "UPDATE order_audit SET status = 'CANCELLED', "
                    "rejection_reason = 'cancelled_during_downtime', "
                    "last_updated_at = ? WHERE order_id = ?",
                    (now_iso, order.order_id),
                )
                logger.warning(
                    "Unresolvable order marked CANCELLED: order_id=%d perm_id=%d strategy=%s symbol=%s",
                    order.order_id,
                    order.perm_id,
                    order.strategy_name,
                    order.symbol,
                    extra=_DOMAIN_ORDER,
                )
            conn.commit()
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to mark unresolvable orders as CANCELLED: %s",
                exc,
                extra=_DOMAIN_ORDER,
            )
        finally:
            conn.close()

    # ── Position Reconciliation (Layer 5) ───────────────────────────────

    async def _reconcile_positions(self) -> list[_PositionDiscrepancy]:
        """Compare virtual ledger positions against broker-reported physicals.

        Computes algebraic sum per contract identity across all strategies,
        compares against broker's ``reqPositions()`` response using exact
        ``Decimal`` equality, filters out intentional closes, and classifies
        any remaining mismatches.

        Returns
        -------
        list[_PositionDiscrepancy]
            All detected position discrepancies (empty if everything matches).
        """
        self._check_kill_switch()
        await self._gateway.request_positions()
        events = await self._collect_events(
            "position_end",
            grace_period_sec=self._position_grace_period_sec,
        )

        # Build physical position dict from broker events
        physical: dict[tuple[str, str, str, str], Decimal] = {}
        physical_identity_by_symbol: dict[str, tuple[str, str, str, str]] = {}
        for ev in events:
            if ev.get("type") != "position":
                continue
            if not self._validate_position_event(ev):
                continue
            contract = ev["contract"]
            identity = self._build_contract_identity(contract)
            qty = to_execution_decimal(ev["position"])
            physical[identity] = physical.get(identity, Decimal("0")) + qty
            # Record the first broker-reported identity for each symbol
            # so _compute_net_virtual_positions() can align virtual keys
            symbol = identity[0]
            if symbol not in physical_identity_by_symbol:
                physical_identity_by_symbol[symbol] = identity

        # Compute virtual side — pass physical identity map so virtual keys
        # use broker-reported (secType, exchange, currency) instead of defaults
        virtual = self._compute_net_virtual_positions(physical_identity_by_symbol)

        # Load intentional closes to filter out expected absences.
        # Returns {(strategy_name, symbol): close_reason} — match by
        # (strategy_name, symbol) pairs rather than bare symbol names to
        # avoid filtering out unrelated positions for the same symbol
        # under a different strategy.
        intentional_closes = self._state_persistence.get_intentionally_closed_positions()
        # Keep the full (strategy, symbol) pair set for precise matching
        intentional_close_pairs: set[tuple[str, str]] = set(intentional_closes.keys())

        # Compare
        all_identities = set(physical.keys()) | set(virtual.keys())
        discrepancies: list[_PositionDiscrepancy] = []

        for identity in all_identities:
            v_qty = virtual.get(identity, Decimal("0"))
            p_qty = physical.get(identity, Decimal("0"))
            delta = v_qty - p_qty

            if delta == Decimal("0"):
                continue

            symbol = identity[0]

            # Check if ANY strategy intentionally closed this symbol
            # (for the virtual_extra → intentional skip path)
            symbol_has_intentional_close = any(sym == symbol for (_strat, sym) in intentional_close_pairs)

            # Classify
            if identity not in virtual or v_qty == Decimal("0"):
                disc_type = "broker_extra"
            elif identity not in physical or p_qty == Decimal("0"):
                if symbol_has_intentional_close:
                    # Intentionally closed, no broker position — expected, skip
                    logger.info(
                        "Intentionally closed position filtered: symbol=%s",
                        symbol,
                        extra=_DOMAIN_ORDER,
                    )
                    continue
                disc_type = "virtual_extra"
            else:
                disc_type = "quantity_mismatch"

            discrepancies.append(
                _PositionDiscrepancy(
                    contract_identity=identity,
                    virtual_qty=v_qty,
                    physical_qty=p_qty,
                    delta=delta,
                    discrepancy_type=disc_type,
                )
            )

        # Secondary PermId cross-reference (informational only)
        if discrepancies:
            self._log_perm_id_diagnostic(discrepancies)

        # Store physical positions for verification pass
        self._last_physical_positions = physical

        return discrepancies

    def _log_perm_id_diagnostic(
        self,
        discrepancies: list[_PositionDiscrepancy],
    ) -> None:
        """Log PermId cross-reference from order_audit for discrepant positions."""
        try:
            conn = self._get_audit_conn()
            try:
                for disc in discrepancies:
                    symbol = disc.contract_identity[0]
                    rows = conn.execute(
                        "SELECT order_id, perm_id, strategy_name, status "
                        "FROM order_audit WHERE symbol = ? "
                        "ORDER BY last_updated_at DESC LIMIT 5",
                        (symbol,),
                    ).fetchall()
                    if rows:
                        logger.info(
                            "PermId diagnostic for %s (%s): recent orders=%s",
                            symbol,
                            disc.discrepancy_type,
                            [(r[0], r[1], r[2], r[3]) for r in rows],
                            extra=_DOMAIN_ORDER,
                        )
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(
                "PermId diagnostic query failed: %s",
                exc,
                extra=_DOMAIN_ORDER,
            )

    def _apply_adoption(
        self,
        discrepancies: list[_PositionDiscrepancy],
    ) -> None:
        """Resolve discrepancies by adjusting virtual state to match broker.

        For each discrepancy type:
        - ``broker_extra``: create orphan position in virtual ledger.
        - ``quantity_mismatch``: adjust relevant strategy position.
        - ``virtual_extra``: zero the virtual position.
        """
        from src.execution.orders.execution import VirtualPosition

        for disc in discrepancies:
            symbol = disc.contract_identity[0]

            if disc.discrepancy_type == "broker_extra":
                # Assign to orphan strategy
                now = datetime.now(UTC)
                orphan_pos = VirtualPosition(
                    strategy_name=ORPHAN_STRATEGY_NAME,
                    symbol=symbol,
                    side="LONG" if disc.physical_qty > Decimal("0") else "SHORT",
                    quantity=disc.physical_qty,
                    avg_entry_price=Decimal("0"),
                    entry_time=now,
                    last_update_time=now,
                    perm_id=None,
                    unrealized_pnl=Decimal("0"),
                    realized_pnl=Decimal("0"),
                    close_reason=None,
                )
                self._ledger.restore_position(orphan_pos)
                self._state_persistence.persist_position(orphan_pos)
                logger.warning(
                    "Adopted broker-extra position: symbol=%s qty=%s → orphan strategy",
                    symbol,
                    disc.physical_qty,
                    extra=_DOMAIN_ORDER,
                )

            elif disc.discrepancy_type == "quantity_mismatch":
                # Find the strategy with this symbol and adjust
                all_positions = self._ledger.get_all_positions()
                adjusted = False
                for strat_name, strat_positions in all_positions.items():
                    if symbol in strat_positions:
                        pos = strat_positions[symbol]
                        # Compute the adjustment needed for this strategy
                        adjustment = disc.physical_qty - disc.virtual_qty
                        new_qty = pos.quantity + adjustment
                        now = datetime.now(UTC)
                        adjusted_pos = VirtualPosition(
                            strategy_name=strat_name,
                            symbol=symbol,
                            side="LONG" if new_qty > Decimal("0") else ("SHORT" if new_qty < Decimal("0") else "FLAT"),
                            quantity=new_qty,
                            avg_entry_price=pos.avg_entry_price,
                            entry_time=pos.entry_time,
                            last_update_time=now,
                            perm_id=pos.perm_id,
                            unrealized_pnl=Decimal("0"),
                            realized_pnl=pos.realized_pnl,
                            close_reason="reconciliation_adopt",
                        )
                        self._ledger.restore_position(adjusted_pos)
                        self._state_persistence.persist_position(adjusted_pos)
                        logger.warning(
                            "Adopted quantity mismatch: strategy=%s symbol=%s virtual=%s → broker=%s (delta=%s)",
                            strat_name,
                            symbol,
                            disc.virtual_qty,
                            disc.physical_qty,
                            disc.delta,
                            extra=_DOMAIN_ORDER,
                        )
                        adjusted = True
                        break  # Adjust first matching strategy only

                if not adjusted:
                    logger.warning(
                        "Quantity mismatch for %s but no strategy holds it — treating as broker_extra",
                        symbol,
                        extra=_DOMAIN_ORDER,
                    )
                    now = datetime.now(UTC)
                    orphan_pos = VirtualPosition(
                        strategy_name=ORPHAN_STRATEGY_NAME,
                        symbol=symbol,
                        side="LONG" if disc.physical_qty > Decimal("0") else "SHORT",
                        quantity=disc.physical_qty,
                        avg_entry_price=Decimal("0"),
                        entry_time=now,
                        last_update_time=now,
                        perm_id=None,
                        unrealized_pnl=Decimal("0"),
                        realized_pnl=Decimal("0"),
                    )
                    self._ledger.restore_position(orphan_pos)
                    self._state_persistence.persist_position(orphan_pos)

            elif disc.discrepancy_type == "virtual_extra":
                # Zero the virtual position via flatten
                all_positions = self._ledger.get_all_positions()
                for strat_name, strat_positions in all_positions.items():
                    if symbol in strat_positions:
                        flat_pos = self._ledger.flatten_position(
                            strat_name,
                            symbol,
                            "reconciliation_adopt",
                        )
                        self._state_persistence.persist_position(flat_pos)
                        logger.warning(
                            "Adopted virtual-extra: strategy=%s symbol=%s zeroed",
                            strat_name,
                            symbol,
                            extra=_DOMAIN_ORDER,
                        )

            # Write incident for each adoption
            self._write_reconciliation_incident(
                event_type="position_adopted",
                details={
                    "contract_identity": list(disc.contract_identity),
                    "virtual_qty": str(disc.virtual_qty),
                    "physical_qty": str(disc.physical_qty),
                    "delta": str(disc.delta),
                    "discrepancy_type": disc.discrepancy_type,
                },
            )
            self._notify_sync(
                f"Position adopted: {symbol} {disc.discrepancy_type} "
                f"(virtual={disc.virtual_qty}, broker={disc.physical_qty})",
                severity="WARNING",
            )

    def _verify_after_adoption(self) -> list[_PositionDiscrepancy]:
        """Single verification pass after adoption — re-compare virtual vs physical.

        Uses the physical positions already collected during
        ``_reconcile_positions()`` (stored in ``self._last_physical_positions``).
        Does NOT re-request from the broker.

        Returns
        -------
        list[_PositionDiscrepancy]
            Any remaining discrepancies (should be empty after successful
            adoption).
        """
        physical = getattr(self, "_last_physical_positions", {})
        virtual = self._compute_net_virtual_positions()

        all_identities = set(physical.keys()) | set(virtual.keys())
        remaining: list[_PositionDiscrepancy] = []

        for identity in all_identities:
            v_qty = virtual.get(identity, Decimal("0"))
            p_qty = physical.get(identity, Decimal("0"))
            delta = v_qty - p_qty

            if delta == Decimal("0"):
                continue

            if identity not in virtual or v_qty == Decimal("0"):
                disc_type = "broker_extra"
            elif identity not in physical or p_qty == Decimal("0"):
                disc_type = "virtual_extra"
            else:
                disc_type = "quantity_mismatch"

            remaining.append(
                _PositionDiscrepancy(
                    contract_identity=identity,
                    virtual_qty=v_qty,
                    physical_qty=p_qty,
                    delta=delta,
                    discrepancy_type=disc_type,
                )
            )

        if remaining:
            logger.critical(
                "Verification after adoption failed: %d discrepancies remain",
                len(remaining),
                extra=_DOMAIN_ORDER,
            )
        else:
            logger.info(
                "Verification after adoption passed — zero discrepancies",
                extra=_DOMAIN_ORDER,
            )

        return remaining

    # ── Async Notification Utility ───────────────────────────────────────

    async def _notify(self, message: str, severity: str) -> None:
        """Send a notification asynchronously with timeout.

        If no notifier is configured, logs at the matching severity level
        and returns.  Delivery failures are logged but never raised.
        """
        if self._notifier is None:
            log_level = logging.CRITICAL if severity == "CRITICAL" else logging.WARNING
            logger.log(log_level, "Notification (no notifier): %s", message, extra=_DOMAIN_CORE)
            return

        try:
            if hasattr(self._notifier, "send"):
                await asyncio.wait_for(
                    self._notifier.send(message, severity=severity),
                    timeout=10.0,
                )
            elif hasattr(self._notifier, "send_sync"):
                self._notifier.send_sync(message, severity=severity)
        except TimeoutError:
            logger.warning(
                "Notification delivery timed out (10s): %s",
                message,
                extra=_DOMAIN_CORE,
            )
        except Exception:
            logger.warning(
                "Notification delivery failed: %s",
                message,
                extra=_DOMAIN_CORE,
            )

    # ── Orchestrator (Layer 6) ───────────────────────────────────────────

    _RECONCILIATION_EVENT_TYPES: frozenset[str] = frozenset(
        {
            "position",
            "position_end",
            "open_order",
            "open_order_end",
            "order_status",
            "exec_details",
            "exec_details_end",
            "commission_report",
        }
    )

    _ELAPSED_TIME_WARNING_THRESHOLD_SEC: float = 15.0
    """Log WARNING if reconciliation takes longer than this."""

    async def run(self) -> ReconciliationResult:  # noqa: PLR0912, PLR0915
        """Execute the full boot reconciliation sequence.

        Returns
        -------
        ReconciliationResult
            ``PASSED`` if all matches, ``ADOPTED`` if discrepancies were
            resolved via auto-adopt, ``FAILED`` if unresolvable.
        """
        start_time = time.monotonic()
        result = ReconciliationResult.PASSED

        try:
            # Step 1: Kill switch check
            self._check_kill_switch()

            # Step 2: Detect previous crash
            self._detect_previous_crash()

            # Step 3: Phase transition booting → reconciling
            self._state_persistence.update_phase("reconciling")

            # Step 4: Burn stale orders (done inside _reconcile_orders, but
            # the task spec says step 4 is explicit — mark_burned_orders is
            # also called at the start of _reconcile_orders, so this is
            # intentionally a no-op duplicate for clarity)

            # Step 5: Verify OrderIdDispenser is seeded
            if self._context.order_id_dispenser is not None and not self._context.order_id_dispenser.is_seeded:
                logger.critical(
                    "OrderIdDispenser not seeded — cannot proceed with reconciliation",
                    extra=_DOMAIN_CORE,
                )
                self._write_reconciliation_incident(
                    event_type="order_id_dispenser_not_seeded",
                    details={"trading_mode": self._trading_mode},
                )
                with contextlib.suppress(StateTransitionError, sqlite3.Error):
                    self._state_persistence.update_phase("crashed")
                return ReconciliationResult.FAILED

            # Step 6: Register as temporary consumer
            self._gateway.register_consumer(
                name="boot_reconciler",
                queue=self._consumer_queue,
                event_types=self._RECONCILIATION_EVENT_TYPES,
            )
            self._consumer_registered = True

            # Step 7: Order reconciliation
            self._check_kill_switch()
            unmatched = await self._reconcile_orders()

            # Step 8: Downtime fill recovery
            self._check_kill_switch()
            await self._recover_downtime_fills(unmatched)

            # Step 8.5: Detect orphaned universe strategies (informational only)
            orphaned_names = self._detect_orphaned_universe_strategies()
            if orphaned_names:
                logger.info(
                    "Detected %d orphaned universe strategies: %s",
                    len(orphaned_names),
                    orphaned_names,
                    extra=_DOMAIN_STRATEGY,
                )

            # Step 9: Position reconciliation
            self._check_kill_switch()
            discrepancies = await self._reconcile_positions()

            # Step 10: Policy enforcement
            if discrepancies:
                self._check_kill_switch()
                if self._reconciliation_policy == "halt_and_alert":
                    logger.critical(
                        "Position discrepancies detected under halt_and_alert policy: %d",
                        len(discrepancies),
                        extra=_DOMAIN_ORDER,
                    )
                    for disc in discrepancies:
                        logger.critical(
                            "Discrepancy: %s virtual=%s broker=%s delta=%s",
                            disc.contract_identity,
                            disc.virtual_qty,
                            disc.physical_qty,
                            disc.delta,
                            extra=_DOMAIN_ORDER,
                        )
                    self._write_reconciliation_incident(
                        event_type="reconciliation_halt",
                        details={
                            "policy": "halt_and_alert",
                            "discrepancy_count": len(discrepancies),
                            "discrepancies": [
                                {
                                    "identity": list(d.contract_identity),
                                    "virtual": str(d.virtual_qty),
                                    "physical": str(d.physical_qty),
                                    "type": d.discrepancy_type,
                                }
                                for d in discrepancies
                            ],
                        },
                    )
                    await self._notify(
                        f"Boot reconciliation HALTED: {len(discrepancies)} position discrepancies",
                        severity="CRITICAL",
                    )
                    with contextlib.suppress(StateTransitionError, sqlite3.Error):
                        self._state_persistence.update_phase("crashed")
                    return ReconciliationResult.FAILED

                # auto_adopt policy
                self._apply_adoption(discrepancies)
                remaining = self._verify_after_adoption()
                if remaining:
                    logger.critical(
                        "Verification after adoption failed: %d discrepancies remain — escalating to FAILED",
                        len(remaining),
                        extra=_DOMAIN_ORDER,
                    )
                    self._write_reconciliation_incident(
                        event_type="adoption_verification_failed",
                        details={"remaining_count": len(remaining)},
                    )
                    with contextlib.suppress(StateTransitionError, sqlite3.Error):
                        self._state_persistence.update_phase("crashed")
                    return ReconciliationResult.FAILED
                result = ReconciliationResult.ADOPTED

            # Step 12: Phase transition → operational
            self._state_persistence.update_phase("operational")

        except SystemExit:
            raise  # Kill switch — propagate
        except (IBKRConnectionError, TimeoutError) as exc:
            logger.critical(
                "Reconciliation failed due to connection/timeout error: %s",
                exc,
                extra=_DOMAIN_CORE,
            )
            self._write_reconciliation_incident(
                event_type="reconciliation_connection_failure",
                details={"error": str(exc), "error_type": type(exc).__name__},
            )
            with contextlib.suppress(StateTransitionError, sqlite3.Error):
                self._state_persistence.update_phase("crashed")
            result = ReconciliationResult.FAILED
        except (StateError, StateTransitionError) as exc:
            logger.critical(
                "Reconciliation failed due to state error: %s",
                exc,
                extra=_DOMAIN_CORE,
            )
            self._write_reconciliation_incident(
                event_type="reconciliation_state_failure",
                details={"error": str(exc)},
            )
            result = ReconciliationResult.FAILED
        finally:
            # Step 11: Deregister consumer (always, even on error)
            if self._consumer_registered:
                try:
                    self._gateway.deregister_consumer("boot_reconciler")
                except Exception:
                    logger.warning("Failed to deregister reconciliation consumer", extra=_DOMAIN_CORE)
                self._consumer_registered = False

        # Step 13: Log elapsed time
        elapsed = time.monotonic() - start_time
        if elapsed > self._ELAPSED_TIME_WARNING_THRESHOLD_SEC:
            logger.warning(
                "Boot reconciliation took %.1f seconds (threshold: 15s)",
                elapsed,
                extra=_DOMAIN_ORDER,
            )
        else:
            logger.info(
                "Boot reconciliation completed in %.1f seconds: %s",
                elapsed,
                result.value,
                extra=_DOMAIN_ORDER,
            )

        return result

    # ── Notification Utility ─────────────────────────────────────────────

    def _notify_sync(self, message: str, severity: str) -> None:
        """Send a notification (best-effort, non-blocking).

        If no notifier is configured, logs at the matching severity level.
        Notification delivery failures are logged but never raised.
        """
        if self._notifier is None:
            log_level = logging.CRITICAL if severity == "CRITICAL" else logging.WARNING
            logger.log(log_level, "Notification (no notifier): %s", message, extra=_DOMAIN_CORE)
            return

        try:
            if hasattr(self._notifier, "send_sync"):
                self._notifier.send_sync(message, severity=severity)
        except Exception:
            logger.warning(
                "Notification delivery failed: %s",
                message,
                extra=_DOMAIN_CORE,
            )

    # ── Incident Journal Utility ─────────────────────────────────────────

    def _write_reconciliation_incident(
        self,
        event_type: str,
        details: dict[str, object],
    ) -> None:
        """Write a reconciliation incident to the incident journal.

        Delegates to ``StatePersistence._write_incident()``.
        Failures are caught and logged — never raised.
        """
        try:
            self._state_persistence._write_incident(
                event_type=event_type,
                details=details,
            )
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Failed to write reconciliation incident for %s: %s",
                event_type,
                exc,
                extra=_DOMAIN_CORE,
            )
