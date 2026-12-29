"""Runtime position monitor — detects external position changes.

Periodically polls ``reqPositions()`` via the gateway, compares
broker-reported physical positions against virtual ledger net
positions, classifies discrepancies via ``reqExecutions()`` cross-
reference, and triggers strategy pauses + ledger correction on
confirmed external closes.

Dependency constraints:
  - Imports from ``src/core/`` (precision) and ``src/execution/_position_utils``
    (shared reconciliation utilities).
  - Does NOT import from ``src/gateway/``, ``src/backtest/``, or ``src/dashboard/``.
  - Gateway typed as ``Any`` at runtime; typed under ``TYPE_CHECKING`` only.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.errors import IBKRError
from src.core.precision import to_execution_decimal
from src.execution.state._position_utils import (
    build_contract_identity,
    compute_net_virtual_positions,
    validate_position_event,
)


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.core.context import LiveContext
    from src.execution.orders.execution import ExecutionManager, VirtualLedger
    from src.execution.state.state import StatePersistence


__all__: list[str] = [
    "DiscrepancyClassification",
    "PositionMonitor",
]


logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag for business-level position monitoring operations."""

_DOMAIN_CORE: dict[str, str] = {"domain": "[SYSTEM.CORE]"}
"""Logging domain tag for infrastructure-level failures."""


# ── DiscrepancyClassification ────────────────────────────────────────────────


@dataclass(frozen=True)
class DiscrepancyClassification:
    """Result of classifying a single symbol's position discrepancy.

    Produced by ``PositionMonitor._classify_single_symbol()`` after
    comparing broker-reported physical positions against virtual
    ledger net positions and cross-referencing recent execution
    reports.

    Attributes:
        symbol: Instrument ticker with a detected mismatch.
        virtual_qty: Net virtual quantity across all strategies.
        physical_qty: Broker-reported physical quantity.
        delta: ``physical_qty - virtual_qty`` — the signed mismatch.
        classification: Discrepancy type. One of:

            - ``"timing_lag"`` — all fills matched, likely in-flight.
            - ``"external_close"`` — unmatched fill PermIds detected.
            - ``"broker_extra"`` — symbol present physically but absent
              from virtual ledger entirely.
            - ``"unexplained"`` — no fills found, or partial match.
            - ``"stale_timing_lag"`` — timing lag persisted beyond
              threshold; escalated for action.

        matched_perm_ids: PermIds from execution reports that matched
            entries in the ``order_audit`` table.
    """

    symbol: str
    virtual_qty: Decimal
    physical_qty: Decimal
    delta: Decimal
    classification: str
    matched_perm_ids: list[int] = field(default_factory=list)


# ── PositionMonitor ──────────────────────────────────────────────────────────


class PositionMonitor:
    """Periodic position discrepancy detector and response engine.

    Runs as an independent ``asyncio.Task`` started after boot
    reconciliation completes.  All external dependencies are
    constructor-injected — no global singletons, no private-attribute
    access across module boundaries.

    Lifecycle:
      1. Register as gateway consumer (position + execution events).
      2. Poll ``reqPositions()`` at ``position_poll_interval_sec``.
      3. Compare broker physicals against virtual ledger net positions.
      4. Classify mismatches via ``reqExecutions()`` cross-reference.
      5. Execute external-close response protocol when confirmed.
      6. Deregister on shutdown.
    """

    # ── Class constants ──────────────────────────────────────────────────

    _MONITOR_EVENT_TYPES: frozenset[str] = frozenset(
        {
            "position",
            "position_end",
            "exec_details",
            "exec_details_end",
        }
    )
    """Gateway event types this consumer subscribes to."""

    _POSITION_END_TIMEOUT_DIVISOR: float = 2.0
    """``poll_interval / this`` gives the base timeout for position_end."""

    _POSITION_END_TIMEOUT_MAX: float = 15.0
    """Hard cap on position_end collection timeout (seconds)."""

    _MAX_CONSECUTIVE_TIMEOUTS: int = 3
    """Consecutive position_end timeouts before CRITICAL escalation."""

    _MAX_CONSECUTIVE_EXCEPTIONS: int = 3
    """Consecutive request_positions exceptions before CRITICAL escalation."""

    _EXEC_RESPONSE_TIMEOUT: float = 10.0
    """Timeout for execution report collection (seconds)."""

    _EXEC_RETRY_DELAY: float = 5.0
    """Delay before retrying failed execution report fetch (seconds)."""

    _STALE_TIMING_LAG_THRESHOLD: int = 3
    """Consecutive timing lags before reclassification to stale."""

    # ── Constructor ──────────────────────────────────────────────────────

    def __init__(  # noqa: PLR0913 — all deps required by design
        self,
        *,
        context: LiveContext,
        gateway: Any,
        ledger: VirtualLedger,
        state_persistence: StatePersistence,
        execution_manager: ExecutionManager,
        kill_switch_event: asyncio.Event,
        shutdown_event: asyncio.Event,
        symbol_adjustment_locks: dict[str, asyncio.Event],
        notifier: Any | None = None,
        apply_broker_events: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._apply_broker_events = apply_broker_events
        self._context = context
        self._config = context.config
        self._gateway = gateway
        self._ledger = ledger
        self._state_persistence = state_persistence
        self._execution_manager = execution_manager
        self._kill_switch_event = kill_switch_event
        self._shutdown_event = shutdown_event
        self._symbol_adjustment_locks = symbol_adjustment_locks
        self._notifier = notifier

        self._poll_interval: int = self._config.monitoring.position_poll_interval_sec
        self._consumer_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._consumer_registered: bool = False
        self._last_check_time: datetime | None = None
        self._consecutive_timeout_count: int = 0
        self._consecutive_exception_count: int = 0
        self._timing_lag_counters: dict[str, int] = {}
        self._physical_identity_map: dict[str, tuple[str, str, str, str]] = {}
        self._polling_halted: bool = False

    # ── Consumer Registration ────────────────────────────────────────────

    def _register_consumer(self) -> None:
        """Register as a gateway consumer for position/execution events.

        On failure, logs CRITICAL and writes an incident journal entry.
        The ``_consumer_registered`` flag remains ``False`` so the caller
        knows not to start the polling loop.
        """
        try:
            self._gateway.register_consumer(
                "position_monitor",
                self._consumer_queue,
                self._MONITOR_EVENT_TYPES,
            )
            self._consumer_registered = True
            logger.info(
                "Position monitor consumer registered",
                extra=_DOMAIN,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            logger.critical(
                "Failed to register position monitor consumer: %s",
                exc,
                extra=_DOMAIN_CORE,
            )
            self._write_incident(
                event_type="position_monitor_consumer_registration_failure",
                details={"error": str(exc)},
            )

    def _deregister_consumer(self) -> None:
        """Deregister from the gateway. No-op if not registered."""
        if self._consumer_registered:
            try:
                self._gateway.deregister_consumer("position_monitor")
            except (ValueError, RuntimeError, OSError) as exc:
                logger.warning(
                    "Failed to deregister position monitor consumer: %s",
                    exc,
                    extra=_DOMAIN_CORE,
                )
            self._consumer_registered = False

    # ── Main Loop ────────────────────────────────────────────────────────

    async def run(self) -> None:
        """Main polling loop.

        1. Register as gateway consumer.
        2. Loop: sleep → guard checks → poll → classify → respond.
        3. Deregister on exit (``finally``).
        """
        self._register_consumer()
        if not self._consumer_registered:
            logger.critical(
                "Position monitor cannot start: consumer registration failed",
                extra=_DOMAIN_CORE,
            )
            return

        try:
            while not self._shutdown_event.is_set() and not self._polling_halted:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._shutdown_event.wait(),
                        timeout=self._poll_interval,
                    )

                if self._shutdown_event.is_set():
                    break

                # Guard: kill switch active → skip silently
                if self._kill_switch_event.is_set():
                    logger.debug(
                        "Position monitor skipping cycle: kill switch active",
                        extra=_DOMAIN,
                    )
                    continue

                # Guard: gateway disconnected → skip
                if not self._gateway.is_connected:
                    logger.debug(
                        "Position monitor skipping cycle: gateway disconnected",
                        extra=_DOMAIN,
                    )
                    continue

                # Guard: session phase must be operational
                session_state = self._state_persistence.get_session_state()
                if session_state is None or session_state.get("phase") != "operational":
                    logger.debug(
                        "Position monitor skipping cycle: session phase=%s",
                        session_state.get("phase") if session_state else None,
                        extra=_DOMAIN,
                    )
                    continue

                try:
                    await self._poll_cycle()
                except (
                    IBKRError,
                    sqlite3.Error,
                    OSError,
                    ValueError,
                    RuntimeError,
                ) as exc:
                    logger.warning(
                        "Position monitor poll cycle error: %s",
                        exc,
                        extra=_DOMAIN,
                    )
        except asyncio.CancelledError:
            logger.info("Position monitor cancelled", extra=_DOMAIN)
            raise
        finally:
            self._deregister_consumer()

    # ── Poll Cycle ───────────────────────────────────────────────────────

    async def _poll_cycle(self) -> None:
        """Execute one position poll and comparison cycle.

        Steps:
          1. Request positions from gateway.
          2. Collect position events until ``position_end``.
          3. Compute net virtual positions via shared utility.
          4. Compare and detect discrepancies.
          5. Classify discrepancies and respond.
          6. Update ``_last_check_time``.
        """
        # Step 1: Request positions
        try:
            await self._gateway.request_positions()
        except (IBKRError, RuntimeError, OSError) as exc:
            self._consecutive_exception_count += 1
            logger.warning(
                "request_positions() failed (consecutive=%d): %s",
                self._consecutive_exception_count,
                exc,
                extra=_DOMAIN,
            )
            if self._consecutive_exception_count >= self._MAX_CONSECUTIVE_EXCEPTIONS:
                logger.critical(
                    "request_positions() failed %d consecutive times — halting position monitor",
                    self._consecutive_exception_count,
                    extra=_DOMAIN_CORE,
                )
                await self._notify(
                    f"Position monitor halted: {self._consecutive_exception_count} "
                    f"consecutive request_positions failures",
                    "CRITICAL",
                )
                self._polling_halted = True
            return

        # Step 2: Collect physical positions
        physical = await self._collect_positions()
        if physical is None:
            self._consecutive_timeout_count += 1
            if self._consecutive_timeout_count >= self._MAX_CONSECUTIVE_TIMEOUTS:
                logger.critical(
                    "position_end timeout %d consecutive times — halting position monitor",
                    self._consecutive_timeout_count,
                    extra=_DOMAIN_CORE,
                )
                await self._notify(
                    f"Position monitor halted: {self._consecutive_timeout_count} consecutive position_end timeouts",
                    "CRITICAL",
                )
                self._polling_halted = True
            return

        # Reset counters on success
        self._consecutive_timeout_count = 0
        self._consecutive_exception_count = 0

        # Step 3: Compute virtual positions, with every fill received so far
        if self._apply_broker_events is not None:
            await self._apply_broker_events()
        virtual = compute_net_virtual_positions(
            self._ledger,
            self._physical_identity_map,
        )

        # Step 4: Compare physical vs virtual
        all_keys = set(physical.keys()) | set(virtual.keys())
        discrepancies: list[tuple[str, Decimal, Decimal, Decimal]] = []

        for identity in all_keys:
            phys_qty = physical.get(identity, Decimal("0"))
            virt_qty = virtual.get(identity, Decimal("0"))
            delta = phys_qty - virt_qty

            if delta == Decimal("0"):
                continue

            symbol = identity[0]

            # Broker-extra: present physically but absent from virtual
            if identity not in virtual:
                logger.warning(
                    "Broker-extra position detected: %s physical=%s (no virtual position)",
                    symbol,
                    phys_qty,
                    extra=_DOMAIN,
                )
                continue

            discrepancies.append((symbol, virt_qty, phys_qty, delta))

        if not discrepancies:
            self._last_check_time = datetime.now(UTC)
            return

        # Step 5: Classify and respond
        classifications = await self._classify_discrepancies(
            discrepancies,
            self._physical_identity_map,
        )

        await self._respond(classifications)

        # Step 6: Update check time
        self._last_check_time = datetime.now(UTC)

    async def _respond(self, classifications: list[DiscrepancyClassification]) -> None:
        """Log every discrepancy, and correct the ledger for those that are not a delay."""
        # Log per-symbol classification
        actionable: list[DiscrepancyClassification] = []
        for cls in classifications:
            if cls.classification == "timing_lag":
                logger.info(
                    "Timing lag for %s: delta=%s (matched_perm_ids=%s)",
                    cls.symbol,
                    cls.delta,
                    cls.matched_perm_ids,
                    extra=_DOMAIN,
                )
            elif cls.classification in ("external_close", "unexplained", "stale_timing_lag"):
                logger.critical(
                    "External close detected for %s: classification=%s delta=%s",
                    cls.symbol,
                    cls.classification,
                    cls.delta,
                    extra=_DOMAIN,
                )
                actionable.append(cls)

        if actionable and self._apply_broker_events is not None:
            actionable = await self._still_different(actionable)
        if actionable:
            await self._handle_external_close(actionable)
            if self._apply_broker_events is not None:
                await self._execution_manager.restore_protection()

    async def _still_different(self, found: list[DiscrepancyClassification]) -> list[DiscrepancyClassification]:
        """Compare once more before changing the ledger.

        A fill of our own may have been on its way during the first
        comparison. It is in the ledger by now.
        """
        await self._gateway.request_positions()
        physical = await self._collect_positions()
        if physical is None:
            return []
        if self._apply_broker_events is not None:
            await self._apply_broker_events()
        virtual = compute_net_virtual_positions(self._ledger, self._physical_identity_map)
        deltas: dict[str, Decimal] = {}
        for identity in physical.keys() | virtual.keys():
            difference = physical.get(identity, Decimal("0")) - virtual.get(identity, Decimal("0"))
            deltas[identity[0]] = deltas.get(identity[0], Decimal("0")) + difference
        return [cls for cls in found if deltas.get(cls.symbol) == cls.delta]

    # ── Position Collection ──────────────────────────────────────────────

    async def _collect_positions(
        self,
    ) -> dict[tuple[str, str, str, str], Decimal] | None:
        """Collect position events from the consumer queue.

        Returns the physical position dict or ``None`` on timeout.
        Dynamic timeout: ``min(poll_interval / 2, 15s)``.
        """
        timeout = min(
            self._poll_interval / self._POSITION_END_TIMEOUT_DIVISOR,
            self._POSITION_END_TIMEOUT_MAX,
        )

        physical: dict[tuple[str, str, str, str], Decimal] = {}
        self._physical_identity_map = {}
        received_end = False
        valid_count = 0

        deadline = asyncio.get_event_loop().time() + timeout

        while asyncio.get_event_loop().time() < deadline:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                event = await asyncio.wait_for(
                    self._consumer_queue.get(),
                    timeout=remaining,
                )
            except TimeoutError:
                break

            event_type = event.get("type")

            if event_type == "position_end":
                received_end = True
                break

            if event_type == "position":
                if not validate_position_event(event):
                    continue
                identity = build_contract_identity(event["contract"])
                qty = to_execution_decimal(event["position"])
                physical[identity] = qty
                symbol = identity[0]
                self._physical_identity_map[symbol] = identity
                valid_count += 1
                continue

            # Discard stray events (e.g. exec_details from prior cycle)
            logger.debug(
                "Position collection discarding stray event type=%s",
                event_type,
                extra=_DOMAIN,
            )

        if not received_end:
            logger.warning(
                "position_end not received within %.1fs timeout",
                timeout,
                extra=_DOMAIN,
            )
            return None

        return physical

    # ── Discrepancy Classification ───────────────────────────────────────

    async def _classify_discrepancies(
        self,
        discrepancies: list[tuple[str, Decimal, Decimal, Decimal]],
        physical_identity_map: dict[str, tuple[str, str, str, str]],  # noqa: ARG002 — reserved for future multi-asset extension
    ) -> list[DiscrepancyClassification]:
        """Classify all discrepancies via batched ``reqExecutions()``.

        Single ``request_executions()`` call per poll cycle.  Fills
        grouped by symbol client-side.  PermId lookup batched into
        a single DB query.
        """
        exec_reports = await self._fetch_execution_reports()

        if exec_reports is None:
            # Cannot determine fills — classify all as unexplained
            return [
                DiscrepancyClassification(
                    symbol=symbol,
                    virtual_qty=virt_qty,
                    physical_qty=phys_qty,
                    delta=delta,
                    classification="unexplained",
                )
                for symbol, virt_qty, phys_qty, delta in discrepancies
            ]

        # Collect all unique PermIds across all fills
        all_perm_ids: set[int] = set()
        for fills in exec_reports.values():
            for fill_event in fills:
                perm_id = fill_event.get("perm_id")
                if isinstance(perm_id, int):
                    all_perm_ids.add(perm_id)

        # Single batched DB query for all PermIds
        known_perm_ids = self._batch_check_known_perm_ids(all_perm_ids)

        # Classify each discrepancy
        classifications: list[DiscrepancyClassification] = []
        for symbol, virt_qty, phys_qty, delta in discrepancies:
            fills = exec_reports.get(symbol, [])
            cls = self._classify_single_symbol(
                symbol=symbol,
                virtual_qty=virt_qty,
                physical_qty=phys_qty,
                delta=delta,
                fills=fills,
                known_perm_ids=known_perm_ids,
            )
            classifications.append(cls)

        return classifications

    async def _fetch_execution_reports(
        self,
    ) -> dict[str, list[dict[str, Any]]] | None:
        """Fetch execution reports grouped by symbol.

        Returns ``None`` if both attempts fail (10s timeout + 5s retry).
        Only processes ``exec_details`` and ``exec_details_end`` events;
        any other event type is silently discarded.
        """
        for attempt in range(2):
            if attempt == 1:
                await asyncio.sleep(self._EXEC_RETRY_DELAY)

            req_id = self._context.request_id_dispenser.next()

            # Build execution filter
            try:
                from ibapi.execution import ExecutionFilter
            except ImportError:
                # Allow tests to work without ibapi installed
                exec_filter = type("ExecutionFilter", (), {"time": ""})()
            else:
                exec_filter = ExecutionFilter()

            if self._last_check_time is not None:
                exec_filter.time = self._last_check_time.strftime("%Y%m%d-%H:%M:%S")
            else:
                exec_filter.time = ""

            try:
                await self._gateway.request_executions(req_id, exec_filter)
            except (IBKRError, RuntimeError, OSError) as exc:
                logger.warning(
                    "request_executions() failed (attempt %d): %s",
                    attempt + 1,
                    exc,
                    extra=_DOMAIN,
                )
                continue

            # Collect response events
            grouped: dict[str, list[dict[str, Any]]] = {}
            deadline = asyncio.get_event_loop().time() + self._EXEC_RESPONSE_TIMEOUT

            while asyncio.get_event_loop().time() < deadline:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    break
                try:
                    event = await asyncio.wait_for(
                        self._consumer_queue.get(),
                        timeout=remaining,
                    )
                except TimeoutError:
                    break

                event_type = event.get("type")

                if event_type == "exec_details_end":
                    return grouped

                if event_type == "exec_details":
                    contract = event.get("contract", {})
                    symbol = contract.get("symbol", "UNKNOWN")
                    grouped.setdefault(symbol, []).append(event)
                    continue

                # Discard stray events (e.g. position events from concurrent request)
                logger.debug(
                    "Exec report collection discarding stray event type=%s",
                    event_type,
                    extra=_DOMAIN,
                )

            logger.warning(
                "exec_details_end not received within %.1fs (attempt %d)",
                self._EXEC_RESPONSE_TIMEOUT,
                attempt + 1,
                extra=_DOMAIN,
            )

        return None

    def _classify_single_symbol(
        self,
        *,
        symbol: str,
        virtual_qty: Decimal,
        physical_qty: Decimal,
        delta: Decimal,
        fills: list[dict[str, Any]],
        known_perm_ids: set[int],
    ) -> DiscrepancyClassification:
        """Classify a single symbol's discrepancy against its fills.

        Uses the pre-fetched ``known_perm_ids`` set rather than
        issuing per-fill DB queries.
        """
        if not fills:
            # No fills found — cannot explain discrepancy
            self._timing_lag_counters.pop(symbol, None)
            return DiscrepancyClassification(
                symbol=symbol,
                virtual_qty=virtual_qty,
                physical_qty=physical_qty,
                delta=delta,
                classification="unexplained",
            )

        # Compute net fill quantity (signed: positive for BUY, negative for SELL)
        net_fill_qty = Decimal("0")
        matched_ids: list[int] = []
        has_unmatched = False

        for fill_event in fills:
            perm_id = fill_event.get("perm_id")
            side = fill_event.get("side", "").upper()
            shares = fill_event.get("shares", 0)
            qty = to_execution_decimal(shares)
            if side in ("SLD", "SELL"):
                qty = -qty
            net_fill_qty += qty

            if isinstance(perm_id, int) and perm_id in known_perm_ids:
                matched_ids.append(perm_id)
            else:
                has_unmatched = True

        # Classification logic
        if has_unmatched:
            # At least one fill not in our order_audit → external close
            self._timing_lag_counters[symbol] = 0
            return DiscrepancyClassification(
                symbol=symbol,
                virtual_qty=virtual_qty,
                physical_qty=physical_qty,
                delta=delta,
                classification="external_close",
                matched_perm_ids=matched_ids,
            )

        # All fills matched — check if net qty explains the delta
        if abs(net_fill_qty - delta) < Decimal("0.0001"):
            # Exact match: timing lag (fill in-flight)
            counter = self._timing_lag_counters.get(symbol, 0) + 1
            self._timing_lag_counters[symbol] = counter

            if counter >= self._STALE_TIMING_LAG_THRESHOLD:
                return DiscrepancyClassification(
                    symbol=symbol,
                    virtual_qty=virtual_qty,
                    physical_qty=physical_qty,
                    delta=delta,
                    classification="stale_timing_lag",
                    matched_perm_ids=matched_ids,
                )

            return DiscrepancyClassification(
                symbol=symbol,
                virtual_qty=virtual_qty,
                physical_qty=physical_qty,
                delta=delta,
                classification="timing_lag",
                matched_perm_ids=matched_ids,
            )

        # All matched but qty mismatch — unexplained
        self._timing_lag_counters.pop(symbol, None)
        return DiscrepancyClassification(
            symbol=symbol,
            virtual_qty=virtual_qty,
            physical_qty=physical_qty,
            delta=delta,
            classification="unexplained",
            matched_perm_ids=matched_ids,
        )

    def _batch_check_known_perm_ids(self, perm_ids: set[int]) -> set[int]:
        """Query ``order_audit`` for all given PermIds in a single query.

        Opens one independent read-only connection to audit DB, executes
        one query, closes.  Returns the subset of PermIds that exist.
        """
        if not perm_ids:
            return set()

        audit_path = self._context.audit_db_path
        if audit_path is None:
            logger.warning(
                "audit_db_path is None — cannot check known PermIds",
                extra=_DOMAIN,
            )
            return set()

        conn: sqlite3.Connection | None = None
        try:
            from src.core.db import open_audit_connection

            conn = open_audit_connection(audit_path)
            placeholders = ",".join("?" for _ in perm_ids)
            rows = conn.execute(
                f"SELECT perm_id FROM order_audit WHERE perm_id IN ({placeholders})",  # noqa: S608 — parameterized via tuple
                tuple(perm_ids),
            ).fetchall()
            return {row[0] for row in rows}
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to query order_audit for PermIds: %s",
                exc,
                extra=_DOMAIN,
            )
            return set()
        finally:
            if conn is not None:
                conn.close()

    # ── External Close Response ──────────────────────────────────────────

    async def _handle_external_close(
        self,
        classifications: list[DiscrepancyClassification],
    ) -> None:
        """Execute the external close response protocol.

        For each confirmed external close:
          1. Lock symbol via ``_symbol_adjustment_locks``.
          2. Compute pro-rata adjustments.
          3. Adjust virtual ledger.
          4. Persist positions (rollback on failure).
          5. Transition active strategies to paused.
          6. Write risk events + incidents.
          7. Send notifications.
          8. Unlock symbol.
        """
        from src.core.errors import StateTransitionError
        from src.execution.orders.execution import VirtualPosition

        for cls in classifications:
            symbol = cls.symbol
            lock_event = asyncio.Event()
            self._symbol_adjustment_locks[symbol] = lock_event

            try:
                await self._process_single_external_close(
                    cls,
                    symbol,
                    VirtualPosition,
                    StateTransitionError,
                )
            finally:
                # Always unlock
                lock_event.set()
                self._symbol_adjustment_locks.pop(symbol, None)

    async def _process_single_external_close(
        self,
        cls: DiscrepancyClassification,
        symbol: str,
        virtual_position_cls: type,
        state_transition_error_cls: type,
    ) -> None:
        """Process a single symbol's external close response.

        Extracted from ``_handle_external_close`` to reduce branch count.
        """
        # Step 2: Compute adjustments
        adjustments = self._compute_pro_rata_adjustments(symbol, cls.delta)

        if not adjustments:
            logger.info(
                "No strategies hold %s — skipping external close adjustment",
                symbol,
                extra=_DOMAIN,
            )
            return

        # Step 3: Adjust virtual ledger
        rollback_info: list[tuple[str, str, Decimal]] = []
        for strategy_name, qty_before, qty_after in adjustments:
            rollback_info.append((strategy_name, symbol, qty_before))
            self._apply_ledger_adjustment(
                strategy_name,
                symbol,
                qty_after,
                virtual_position_cls,
            )

        # Step 4: Persist positions
        if not self._persist_adjusted_positions(adjustments, symbol, rollback_info):
            await self._notify(
                f"Position monitor HALTED: persist failure for {symbol} — rollback applied",
                "CRITICAL",
            )
            return

        # Step 5: Transition active strategies to paused
        for strategy_name, _qb, _qa in adjustments:
            try:
                current_state = self._state_persistence.get_state(strategy_name)
                if current_state == "active":
                    self._state_persistence.transition_state(
                        strategy_name,
                        "paused",
                        reason="external_close_detected",
                    )
            except (state_transition_error_cls, KeyError) as exc:
                logger.warning(
                    "Cannot transition %s to paused: %s",
                    strategy_name,
                    exc,
                    extra=_DOMAIN,
                )

        # Step 6: Write risk events (best-effort)
        for strategy_name, _qb, _qa in adjustments:
            try:
                self._state_persistence.write_risk_event(
                    strategy_name=strategy_name,
                    symbol=symbol,
                    event_type="risk_gate_rejection",
                    reason="external_close_detected",
                    severity="CRITICAL",
                )
            except (sqlite3.Error, ValueError):
                # Best-effort secondary write — see friction log Feature 4.5
                logger.warning(
                    "Failed to write risk event for %s/%s",
                    strategy_name,
                    symbol,
                    extra=_DOMAIN,
                )

        # Step 7: Write incident
        self._write_incident(
            event_type="external_close_detected",
            details={
                "symbol": symbol,
                "classification": cls.classification,
                "delta": str(cls.delta),
                "virtual_qty": str(cls.virtual_qty),
                "physical_qty": str(cls.physical_qty),
                "matched_perm_ids": cls.matched_perm_ids,
                "adjustments": [
                    {
                        "strategy": s,
                        "qty_before": str(qb),
                        "qty_after": str(qa),
                    }
                    for s, qb, qa in adjustments
                ],
            },
        )

        # Step 8: Notify
        await self._notify(
            f"External close detected: {symbol} (delta={cls.delta}, classification={cls.classification})",
            "CRITICAL",
        )

    def _apply_ledger_adjustment(
        self,
        strategy_name: str,
        symbol: str,
        qty_after: Decimal,
        virtual_position_cls: type,
    ) -> None:
        """Apply a single ledger adjustment for one strategy+symbol."""
        if qty_after > Decimal("0"):
            new_side = "LONG"
        elif qty_after < Decimal("0"):
            new_side = "SHORT"
        else:
            new_side = "FLAT"

        current_pos = self._ledger.get_position(strategy_name, symbol)

        adjusted_pos = virtual_position_cls(
            strategy_name=strategy_name,
            symbol=symbol,
            side=new_side,
            quantity=qty_after,
            avg_entry_price=current_pos.avg_entry_price,
            entry_time=current_pos.entry_time,
            last_update_time=datetime.now(UTC),
            perm_id=current_pos.perm_id,
            unrealized_pnl=Decimal("0"),
            realized_pnl=current_pos.realized_pnl,
            close_reason="external_close" if qty_after == Decimal("0") else None,
            sec_type=current_pos.sec_type,
        )
        self._ledger.restore_position(adjusted_pos)

    def _persist_adjusted_positions(
        self,
        adjustments: list[tuple[str, Decimal, Decimal]],
        symbol: str,
        rollback_info: list[tuple[str, str, Decimal]],
    ) -> bool:
        """Persist all adjusted positions. Returns False on failure (with rollback)."""
        try:
            for strategy_name, _qb, _qa in adjustments:
                persisted_pos = self._ledger.get_position(strategy_name, symbol)
                self._state_persistence.persist_position(persisted_pos)
        except (sqlite3.Error, OSError) as exc:
            logger.critical(
                "Failed to persist adjusted positions for %s: %s — rolling back",
                symbol,
                exc,
                extra=_DOMAIN_CORE,
            )
            self._rollback_adjustments(rollback_info)
            self._write_incident(
                event_type="external_close_persist_failure",
                details={
                    "symbol": symbol,
                    "error": str(exc),
                    "adjustments": [{"strategy": s, "qty_before": str(q)} for s, _, q in rollback_info],
                },
            )
            self._polling_halted = True
            # Cannot await _notify here (sync method); caller handles
            return False
        return True

    def _compute_pro_rata_adjustments(
        self,
        symbol: str,
        delta: Decimal,
    ) -> list[tuple[str, Decimal, Decimal]]:
        """Compute proportional position adjustments across strategies.

        Returns a list of ``(strategy_name, qty_before, qty_after)``
        tuples.  The ratio is capped at 1.0 to prevent sign flips.
        """
        all_positions = self._ledger.get_all_positions()

        affected: list[tuple[str, Decimal]] = []
        total_virtual = Decimal("0")

        for strategy_name, positions in all_positions.items():
            pos = positions.get(symbol)
            if pos is not None and pos.quantity != Decimal("0"):
                affected.append((strategy_name, pos.quantity))
                total_virtual += abs(pos.quantity)

        if total_virtual == Decimal("0") or not affected:
            return []

        # Ratio: how much of each strategy's position to remove
        ratio = min(abs(delta) / total_virtual, Decimal("1"))

        adjustments: list[tuple[str, Decimal, Decimal]] = []
        for strategy_name, qty_before in affected:
            adjustment_abs = abs(qty_before) * ratio

            if delta < Decimal("0"):
                # Physical is less than virtual → reduce positions
                if qty_before > Decimal("0"):
                    qty_after = max(qty_before - adjustment_abs, Decimal("0"))
                else:
                    qty_after = min(qty_before + adjustment_abs, Decimal("0"))
            elif qty_before > Decimal("0"):
                # Physical is more than virtual, strategy is long → increase
                qty_after = qty_before + adjustment_abs
            else:
                # Physical is more than virtual, strategy is short → increase magnitude
                qty_after = qty_before - adjustment_abs

            adjustments.append((strategy_name, qty_before, qty_after))

        return adjustments

    def _rollback_adjustments(
        self,
        adjustments: list[tuple[str, str, Decimal]],
    ) -> None:
        """Restore all positions to their original quantities.

        Called when ``persist_position()`` fails to ensure the
        in-memory ledger returns to a consistent state.
        """
        from src.execution.orders.execution import VirtualPosition

        for strategy_name, symbol, original_qty in adjustments:
            logger.critical(
                "Rolling back %s/%s to quantity=%s",
                strategy_name,
                symbol,
                original_qty,
                extra=_DOMAIN,
            )

            current_pos = self._ledger.get_position(strategy_name, symbol)

            if original_qty > Decimal("0"):
                side = "LONG"
            elif original_qty < Decimal("0"):
                side = "SHORT"
            else:
                side = "FLAT"

            restored = VirtualPosition(
                strategy_name=strategy_name,
                symbol=symbol,
                side=side,
                quantity=original_qty,
                avg_entry_price=current_pos.avg_entry_price,
                entry_time=current_pos.entry_time,
                last_update_time=datetime.now(UTC),
                perm_id=current_pos.perm_id,
                unrealized_pnl=Decimal("0"),
                realized_pnl=current_pos.realized_pnl,
                sec_type=current_pos.sec_type,
            )
            self._ledger.restore_position(restored)

    # ── Notification & Incident Helpers ──────────────────────────────────

    async def _notify(self, message: str, severity: str) -> None:
        """Best-effort notification delivery.

        If no notifier is configured, logs at the matching severity
        level.  Delivery failures are logged and swallowed.
        """
        if self._notifier is None:
            log_method = getattr(logger, severity.lower(), logger.warning)
            log_method(
                "Notification (no notifier): %s",
                message,
                extra=_DOMAIN,
            )
            return

        try:
            await asyncio.wait_for(
                self._notifier.send(message, severity=severity),
                timeout=10.0,
            )
        except (TimeoutError, OSError, RuntimeError) as exc:
            # Best-effort secondary notification — see friction log Feature 4.5
            logger.warning(
                "Notification delivery failed: %s (message=%s)",
                exc,
                message,
                extra=_DOMAIN,
            )

    def _write_incident(self, event_type: str, details: dict[str, object]) -> None:
        """Best-effort incident journal write.

        Delegates to ``StatePersistence.write_incident()``.
        Catches errors gracefully — must not interfere with the
        primary operation.
        """
        try:
            self._state_persistence.write_incident(
                event_type=event_type,
                details=details,
            )
        except (sqlite3.Error, OSError) as exc:
            # Best-effort secondary write — see friction log Feature 4.5
            logger.warning(
                "Failed to write incident (type=%s): %s",
                event_type,
                exc,
                extra=_DOMAIN,
            )
