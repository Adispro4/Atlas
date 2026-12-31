"""Graceful shutdown orchestrator — pause and full teardown modes.

Feature 5.5: Provides ``ShutdownManager`` which coordinates orderly
process teardown.  Two modes — pause (halt signals, preserve
positions) and full shutdown (persist state, disconnect, exit) —
triggered by OS signals, programmatic API, or future dashboard
routes.  The kill switch (Feature 5.4) always preempts graceful
shutdown.

``ShutdownManager`` is a composition-over-inheritance orchestrator
that calls existing methods on ``StatePersistence``, ``IBKRGateway``,
``ExecutionManager``, ``VirtualLedger``, and ``CapitalAllocator``
in a defined sequence with per-phase timeout budgets.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import signal
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.errors import IBKRConnectionError, StateTransitionError
from src.execution.state.state import SHUTDOWN_PAUSE_REASON


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.config import SystemConfig
    from src.core.types import NotifierProtocol
    from src.data.live.feed_manager import FeedManager
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orchestration.dispatcher import StrategyDispatcher
    from src.execution.orders.execution import ExecutionManager, VirtualLedger
    from src.execution.orders.risk import KillSwitchMonitor, TickBasedEquityProvider
    from src.execution.state.state import StatePersistence
    from src.gateway.gateway import IBKRGateway

__all__: list[str] = ["ShutdownManager"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}
_ORDER_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}


_FINISH_EXITS_TIMEOUT_SECONDS: float = 7.0
"""An exit needs up to 1 s to notice the shutdown and 5 s for its cancel to be confirmed."""


class ShutdownManager:
    """Orchestrates pause and full shutdown teardown sequences.

    Coordinates the four-phase shutdown protocol and the pause/resume
    lifecycle.  All dependencies injected via constructor — no global
    singletons, no monkey-patching.

    The kill switch (Feature 5.4) always preempts graceful shutdown.
    ShutdownManager never cancels, clears, or modifies the
    ``kill_switch_event`` or the ``KillSwitchMonitor`` task.
    """

    def __init__(  # noqa: PLR0913 — keyword-only DI constructor per design.md
        self,
        *,
        config: SystemConfig,
        shutdown_event: asyncio.Event,
        kill_switch_event: asyncio.Event,
        gateway: IBKRGateway,
        state_persistence: StatePersistence,
        ledger: VirtualLedger,
        execution_manager: ExecutionManager,
        kill_switch_monitor: KillSwitchMonitor,
        capital_allocator: CapitalAllocator | None,
        equity_provider: TickBasedEquityProvider,
        dispatcher_task: asyncio.Task[None] | None,
        dispatcher: StrategyDispatcher | None = None,
        notifier: NotifierProtocol | None = None,
        process_start_time: float | None = None,
        config_path: Path | None = None,
        last_tick_time_provider: FeedManager | None = None,
    ) -> None:
        """Initialize with all dependencies.

        Parameters
        ----------
        config : SystemConfig
            Validated system configuration (frozen Pydantic model).
        shutdown_event : asyncio.Event
            Shared event — set to initiate shutdown, cleared on resume.
        kill_switch_event : asyncio.Event
            Shared event — set by KillSwitchMonitor. Read-only for
            ShutdownManager (never set, cleared, or modified).
        gateway : IBKRGateway
            TWS connection for cancel_order,
            disconnect, and is_connected checks.
        state_persistence : StatePersistence
            SQLite persistence layer for strategy state, HWM, snapshots.
        ledger : VirtualLedger
            In-memory position tracker.
        execution_manager : ExecutionManager
            Provides on_order_status fill processing during drain.
        kill_switch_monitor : KillSwitchMonitor
            Provides high_water_mark property for snapshot.
        capital_allocator : CapitalAllocator or None
            Provides get_all_summaries() for snapshot.
        equity_provider : TickBasedEquityProvider
            Provides get_equity() for snapshot equity value.
        dispatcher_task : asyncio.Task or None
            The StrategyDispatcher.run() task. ShutdownManager awaits
            its completion during Phase 1.
        dispatcher : StrategyDispatcher or None
            The dispatcher instance. Used by resume() to re-invoke
            run(new_event).
        notifier : NotifierProtocol or None
            Optional Telegram notifier (Feature 6.1).
        process_start_time : float or None
            time.monotonic() value from process boot.
        config_path : Path or None
            Absolute path to the config YAML file for SHA-256 hash.
        """
        self._config: SystemConfig = config
        self._shutdown_event: asyncio.Event = shutdown_event
        self._kill_switch_event: asyncio.Event = kill_switch_event
        self._gateway: IBKRGateway = gateway
        self._state_persistence: StatePersistence = state_persistence
        self._ledger: VirtualLedger = ledger
        self._execution_manager: ExecutionManager = execution_manager
        self._kill_switch_monitor: KillSwitchMonitor = kill_switch_monitor
        self._capital_allocator: CapitalAllocator | None = capital_allocator
        self._equity_provider: TickBasedEquityProvider = equity_provider
        self._dispatcher_task: asyncio.Task[None] | None = dispatcher_task
        self._dispatcher: StrategyDispatcher | None = dispatcher
        self._notifier: NotifierProtocol | None = notifier
        self._process_start_time: float | None = process_start_time
        self._config_path: Path | None = config_path
        self._last_tick_time_provider: FeedManager | None = last_tick_time_provider

        # ── Tracking state ───────────────────────────────────────────
        self._shutdown_in_progress: bool = False
        self._is_paused: bool = False
        self._mode: str | None = None
        self._trigger_source: str | None = None
        self._reason: str | None = None
        self._signal_handlers_registered: bool = False
        self._phase3_executed: bool = False
        self._post_snapshot_fills: int = 0
        self._snapshot_taken: bool = False

    # ── State tracking properties ────────────────────────────────────

    @property
    def shutdown_in_progress(self) -> bool:
        """Whether a shutdown or pause is currently in progress."""
        return self._shutdown_in_progress

    @property
    def is_paused(self) -> bool:
        """Whether the system is currently in pause mode."""
        return self._is_paused

    @property
    def mode(self) -> str | None:
        """The active shutdown mode ('pause' or 'full'), or None."""
        return self._mode

    def set_dispatcher_task(self, task: asyncio.Task[None]) -> None:
        """Set the dispatcher task reference.

        Public setter — avoids external callers mutating the private
        ``_dispatcher_task`` attribute directly.
        """
        self._dispatcher_task = task

    def record_post_snapshot_fill(
        self,
        order_id: int,
        strategy_name: str,
        symbol: str,
        filled_qty: float,
        fill_price: float,
    ) -> None:
        """Record a fill that arrived after the Phase 2 snapshot was taken.

        Called by ``ExecutionManager.on_order_status()`` when a fill event
        arrives while ``shutdown_in_progress`` is True and the snapshot
        has already been written.  Increments the post-snapshot fill
        counter so Phase 2 can re-persist the ledger if time permits
        (Req 8.3, 8.4).
        """
        if not self._snapshot_taken:
            return
        self._post_snapshot_fills += 1
        logger.warning(
            "Post-snapshot fill: order_id=%d strategy=%s symbol=%s qty=%.2f price=%.4f",
            order_id,
            strategy_name,
            symbol,
            filled_qty,
            fill_price,
            extra=_ORDER_DOMAIN,
        )

    # ── Internal helpers ─────────────────────────────────────────────

    def _resolve_mode(self) -> str:
        """Resolve shutdown mode from config, with fallback to 'full'.

        Should never fail after Pydantic validation, but defensive
        programming per Req 1.7.
        """
        cfg_mode = self._config.shutdown.mode
        if cfg_mode in {"pause", "full"}:
            return cfg_mode
        logger.warning(
            "Invalid shutdown.mode in config: %r — defaulting to 'full'",
            cfg_mode,
            extra=_DOMAIN,
        )
        return "full"

    async def _build_snapshot(self, *, trigger_source: str) -> dict[str, object]:  # noqa: PLR0912, PLR0915
        """Construct the state snapshot dict for persistence.

        Async because ``TickBasedEquityProvider.get_equity()`` is an
        async method.  Each data source is wrapped in try/except so a
        single failure does not prevent the snapshot from being built.

        All ``Decimal`` values are converted to ``str`` — never
        ``float()`` — per ``tech_constraints.md`` §1.
        """
        snapshot: dict[str, object] = {}

        # ── Strategy states ──────────────────────────────────────────
        try:
            snapshot["strategy_states"] = self._state_persistence.get_all_states()
        except Exception:
            logger.warning("Snapshot: failed to read strategy states", exc_info=True, extra=_DOMAIN)
            snapshot["strategy_states"] = None

        # ── Positions ────────────────────────────────────────────────
        try:
            all_positions = self._ledger.get_all_positions()
            # Convert VirtualPosition frozen dataclasses to serializable dicts
            serialized: dict[str, dict[str, dict[str, object]]] = {}
            for strat_name, symbols in all_positions.items():
                serialized[strat_name] = {}
                for symbol, pos in symbols.items():
                    serialized[strat_name][symbol] = {
                        "side": pos.side,
                        "quantity": str(pos.quantity),
                        "avg_entry_price": str(pos.avg_entry_price),
                        "unrealized_pnl": str(pos.unrealized_pnl),
                        "realized_pnl": str(pos.realized_pnl),
                        "perm_id": pos.perm_id,
                    }
            snapshot["positions"] = serialized
        except Exception:
            logger.warning("Snapshot: failed to read positions", exc_info=True, extra=_DOMAIN)
            snapshot["positions"] = None

        # ── Working orders ───────────────────────────────────────────
        try:
            snapshot["working_orders"] = self._state_persistence.get_cancellable_order_ids()
        except Exception:
            logger.warning("Snapshot: failed to read working orders", exc_info=True, extra=_DOMAIN)
            snapshot["working_orders"] = None

        # ── Equity ───────────────────────────────────────────────────
        try:
            equity: Decimal = await self._equity_provider.get_equity()
            snapshot["equity"] = str(equity)
        except Exception:
            logger.warning("Snapshot: failed to read equity", exc_info=True, extra=_DOMAIN)
            snapshot["equity"] = None

        # ── High-water mark ──────────────────────────────────────────
        try:
            hwm = self._kill_switch_monitor.high_water_mark
            snapshot["high_water_mark"] = str(hwm) if hwm is not None else None
        except Exception:
            logger.warning("Snapshot: failed to read HWM", exc_info=True, extra=_DOMAIN)
            snapshot["high_water_mark"] = None

        # ── Capital summaries ────────────────────────────────────────
        if self._capital_allocator is not None:
            try:
                summaries = self._capital_allocator.get_all_summaries()
                snapshot["capital_summaries"] = {
                    name: {
                        "weight": str(s.weight),
                        "allocated": str(s.allocated),
                        "exposure": str(s.exposure),
                        "available": str(s.available),
                    }
                    for name, s in summaries.items()
                }
            except Exception:
                logger.warning("Snapshot: failed to read capital summaries", exc_info=True, extra=_DOMAIN)
                snapshot["capital_summaries"] = None
        else:
            snapshot["capital_summaries"] = None

        # ── Config hash ──────────────────────────────────────────────
        if self._config_path is not None:
            try:
                snapshot["config_hash"] = hashlib.sha256(self._config_path.read_bytes()).hexdigest()
            except Exception:
                logger.warning("Snapshot: failed to compute config hash", exc_info=True, extra=_DOMAIN)
                snapshot["config_hash"] = None
        else:
            snapshot["config_hash"] = None

        # ── Shutdown metadata ────────────────────────────────────────
        uptime: float | None = None
        if self._process_start_time is not None:
            uptime = time.monotonic() - self._process_start_time

        snapshot["shutdown_metadata"] = {
            "mode": self._mode,
            "trigger_source": trigger_source,
            "reason": self._reason,
            "timestamp": datetime.now(UTC).isoformat(),
            "uptime_seconds": uptime,
        }
        snapshot["trading_mode"] = self._config.ibkr.trading_mode

        return snapshot

    # ── Public API ───────────────────────────────────────────────────

    async def initiate(self, mode: str, *, trigger: str = "programmatic", reason: str | None = None) -> None:
        """Programmatic shutdown/pause trigger.

        Parameters
        ----------
        mode : str
            ``"pause"`` or ``"full"``.
        trigger : str
            Who or what asked for it, for the shutdown snapshot.
        reason : str or None
            Why, in plain English. It is saved as a risk event and part of the alert.

        Raises
        ------
        ValueError
            If mode is not ``"pause"`` or ``"full"``.
        """
        # Step 1: Validate mode
        if mode not in {"pause", "full"}:
            msg = f"Invalid shutdown mode: {mode!r}. Must be 'pause' or 'full'."
            raise ValueError(msg)

        # Step 2: Kill switch already active — bail
        if self._kill_switch_event.is_set():
            logger.warning(
                "Kill switch already active — shutdown not initiated",
                extra=_DOMAIN,
            )
            return

        # Step 3: Idempotency — already in progress
        if self._shutdown_in_progress:
            logger.warning(
                "Shutdown already in progress (mode=%s), ignoring duplicate initiate()",
                self._mode,
                extra=_DOMAIN,
            )
            return

        # Step 4: Set tracking state
        self._mode = mode
        self._trigger_source = trigger
        self._reason = reason
        self._shutdown_in_progress = True

        # Step 5: Signal the dispatcher and other consumers
        self._shutdown_event.set()

        logger.info(
            "Shutdown initiated: mode=%s, trigger=%s%s",
            mode,
            trigger,
            f", reason: {reason}" if reason else "",
            extra=_DOMAIN,
        )

    async def _run_pause(self) -> int:  # noqa: PLR0912, PLR0915
        """Execute pause-mode sequence. Returns exit code 0."""
        # Step 1: Persist HWM first
        hwm = self._kill_switch_monitor.high_water_mark
        if hwm is not None:
            try:
                self._state_persistence.persist_hwm(hwm)
            except Exception:
                logger.warning("Pause: failed to persist HWM", exc_info=True, extra=_DOMAIN)

        # Step 2: Transition strategies — active → paused
        transitioned: list[str] = []
        try:
            all_states = self._state_persistence.get_all_states()
        except Exception:
            logger.warning("Pause: failed to read strategy states", exc_info=True, extra=_DOMAIN)
            all_states = {}

        skip_states = frozenset({"paused", "isolated", "flattened", "disabled"})
        for name, state in all_states.items():
            if state in skip_states:
                continue
            if state == "active":
                try:
                    self._state_persistence.transition_state(name, "paused", reason="graceful_pause")
                    transitioned.append(name)
                except (StateTransitionError, KeyError) as exc:
                    logger.warning(
                        "Pause: failed to transition strategy '%s': %s",
                        name,
                        exc,
                        extra=_DOMAIN,
                    )

        # Step 3: Cancel entry orders (parent_id IS NULL only)
        await self._finish_exits()
        cancelled_ids: list[int] = []
        try:
            order_ids = self._state_persistence.get_cancellable_order_ids()
        except Exception:
            logger.warning("Pause: failed to read cancellable orders", exc_info=True, extra=_DOMAIN)
            order_ids = []

        for oid in order_ids:
            try:
                await self._gateway.cancel_order(oid)
                cancelled_ids.append(oid)
                logger.info(
                    "Pause: cancelled entry order %d",
                    oid,
                    extra=_ORDER_DOMAIN,
                )
                # Req 2.8: Update order_audit with cancellation reason
                try:
                    self._state_persistence.update_order_status_on_cancel(oid, rejection_reason="graceful_pause")
                except Exception:
                    logger.warning(
                        "Pause: failed to update audit for cancelled order %d",
                        oid,
                        exc_info=True,
                        extra=_ORDER_DOMAIN,
                    )
            except IBKRConnectionError as exc:
                logger.warning(
                    "Pause: failed to cancel order %d: %s",
                    oid,
                    exc,
                    extra=_ORDER_DOMAIN,
                )

        # Step 4: Write risk event
        try:
            self._state_persistence.write_risk_event(
                strategy_name="*",
                symbol="*",
                event_type="graceful_pause",
                reason="Operator-initiated pause",
                severity="INFO",
            )
        except Exception:
            logger.warning("Pause: failed to write risk event", exc_info=True, extra=_DOMAIN)

        # Step 5: Write incident record
        try:
            incident_details: dict[str, object] = {
                "transitioned_strategies": {name: all_states.get(name, "unknown") for name in transitioned},
                "cancelled_order_ids": cancelled_ids,
                "open_positions": self._summarize_positions(),
                "high_water_mark": str(hwm) if hwm is not None else None,
            }
            self._state_persistence.write_incident(
                event_type="graceful_pause",
                details=incident_details,
            )
        except Exception:
            logger.warning("Pause: failed to write incident record", exc_info=True, extra=_DOMAIN)

        # Step 6: Telegram alert
        if self._notifier is not None:
            try:
                await self._notifier.send_alert(
                    severity="INFO",
                    event_type="shutdown",
                    message=(
                        f"System paused ({self._config.ibkr.trading_mode}): {len(transitioned)} strategies paused"
                    ),
                )
            except Exception:
                logger.warning("Pause: Telegram alert failed", exc_info=True, extra=_DOMAIN)

        # Step 7: Set paused flag
        self._is_paused = True
        logger.info(
            "Pause complete: %d strategies paused, %d orders cancelled",
            len(transitioned),
            len(cancelled_ids),
            extra=_DOMAIN,
        )
        return 0

    def _summarize_positions(self) -> list[dict[str, object]]:
        """Build a compact position summary for incident records."""
        result: list[dict[str, object]] = []
        try:
            all_pos = self._ledger.get_all_positions()
            for strat_name, symbols in all_pos.items():
                for symbol, pos in symbols.items():
                    if pos.quantity != Decimal("0"):
                        result.append(
                            {
                                "strategy_name": strat_name,
                                "symbol": symbol,
                                "quantity": str(pos.quantity),
                                "side": pos.side,
                            }
                        )
        except Exception:
            logger.warning("Failed to summarize positions", exc_info=True, extra=_DOMAIN)
        return result

    async def _run_full_shutdown(self) -> int:
        """Execute four-phase full shutdown. Returns 0 or 2."""
        start_mono = time.monotonic()
        total_budget = self._config.shutdown.total_budget_seconds
        phase_completion: dict[str, bool] = {
            "phase1": False,
            "phase2": False,
            "phase3": False,
            "phase4": False,
        }

        # ── Phase 1: Signal Halt + Order Handling ────────────────────
        effective = self._effective_timeout(
            self._config.shutdown.phase1_timeout_seconds,
            total_budget,
            start_mono,
        )
        if effective <= 0:
            return self._budget_exhausted(phase_completion, start_mono)
        logger.info(
            "Phase 1: Signal Halt + Order Handling (ceiling=%ds)",
            self._config.shutdown.phase1_timeout_seconds,
            extra=_DOMAIN,
        )
        phase1_start = time.monotonic()
        try:
            await asyncio.wait_for(self._phase1_signal_halt(), timeout=effective)
            phase_completion["phase1"] = True
            logger.info(
                "Phase 1 completed in %.1fs",
                time.monotonic() - phase1_start,
                extra=_DOMAIN,
            )
        except TimeoutError:
            logger.warning(
                "Phase 1 timed out after %.1fs",
                time.monotonic() - start_mono,
                extra=_DOMAIN,
            )

        # ── Phase 2: State Persistence ───────────────────────────────
        effective = self._effective_timeout(
            self._config.shutdown.phase2_timeout_seconds,
            total_budget,
            start_mono,
        )
        if effective <= 0:
            return self._budget_exhausted(phase_completion, start_mono)
        logger.info(
            "Phase 2: State Persistence (ceiling=%ds)",
            self._config.shutdown.phase2_timeout_seconds,
            extra=_DOMAIN,
        )
        phase2_start = time.monotonic()
        try:
            await asyncio.wait_for(self._phase2_state_persistence(), timeout=effective)
            phase_completion["phase2"] = True
            logger.info(
                "Phase 2 completed in %.1fs",
                time.monotonic() - phase2_start,
                extra=_DOMAIN,
            )
        except TimeoutError:
            logger.warning(
                "Phase 2 timed out after %.1fs",
                time.monotonic() - start_mono,
                extra=_DOMAIN,
            )

        # ── Phase 3: Gateway Disconnect ──────────────────────────────
        effective = self._effective_timeout(
            self._config.shutdown.phase3_timeout_seconds,
            total_budget,
            start_mono,
        )
        if effective <= 0:
            return self._budget_exhausted(phase_completion, start_mono)
        logger.info(
            "Phase 3: Gateway Disconnect (ceiling=%ds)",
            self._config.shutdown.phase3_timeout_seconds,
            extra=_DOMAIN,
        )
        phase3_start = time.monotonic()
        try:
            await asyncio.wait_for(self._phase3_gateway_disconnect(), timeout=effective)
            phase_completion["phase3"] = True
            logger.info(
                "Phase 3 completed in %.1fs",
                time.monotonic() - phase3_start,
                extra=_DOMAIN,
            )
        except TimeoutError:
            logger.warning(
                "Phase 3 timed out after %.1fs",
                time.monotonic() - start_mono,
                extra=_DOMAIN,
            )

        # ── Phase 4: Final Cleanup ───────────────────────────────────
        effective = self._effective_timeout(
            self._config.shutdown.phase4_timeout_seconds,
            total_budget,
            start_mono,
        )
        if effective <= 0:
            return self._budget_exhausted(phase_completion, start_mono)
        logger.info(
            "Phase 4: Final Cleanup (ceiling=%ds)",
            self._config.shutdown.phase4_timeout_seconds,
            extra=_DOMAIN,
        )
        phase4_start = time.monotonic()
        try:
            await asyncio.wait_for(self._phase4_final_cleanup(), timeout=effective)
            phase_completion["phase4"] = True
            logger.info(
                "Phase 4 completed in %.1fs",
                time.monotonic() - phase4_start,
                extra=_DOMAIN,
            )
        except TimeoutError:
            logger.warning(
                "Phase 4 timed out after %.1fs",
                time.monotonic() - start_mono,
                extra=_DOMAIN,
            )

        total_duration = time.monotonic() - start_mono
        exit_code = 0
        logger.info(
            "Shutdown complete: duration=%.1fs exit_code=%d phases=%s",
            total_duration,
            exit_code,
            phase_completion,
            extra=_DOMAIN,
        )
        return exit_code

    def _effective_timeout(
        self,
        phase_ceiling: int,
        total_budget: int,
        start_mono: float,
    ) -> float:
        """Compute effective timeout: min(ceiling, remaining budget)."""
        elapsed = time.monotonic() - start_mono
        remaining = total_budget - elapsed
        return min(float(phase_ceiling), remaining)

    def _budget_exhausted(
        self,
        phase_completion: dict[str, bool],
        start_mono: float,
    ) -> int:
        """Log CRITICAL and return exit code 2 when budget is fully consumed."""
        completed = [k for k, v in phase_completion.items() if v]
        skipped = [k for k, v in phase_completion.items() if not v]
        logger.critical(
            "Shutdown budget exhausted after %.1fs: completed=%s skipped=%s — exit code 2",
            time.monotonic() - start_mono,
            completed,
            skipped,
            extra=_DOMAIN,
        )
        return 2

    async def _phase1_signal_halt(self) -> None:  # noqa: PLR0912, PLR0915
        """Phase 1: halt signals, transition strategies, handle orders."""
        # (a) Update session phase
        try:
            self._state_persistence.update_phase("shutting_down")
        except StateTransitionError:
            # EC-7: shutdown during reconciliation — use "crashed" special rule
            try:
                self._state_persistence.update_phase("crashed")
            except Exception:
                logger.warning("Phase 1: failed to update session phase", exc_info=True, extra=_DOMAIN)

        # (b) Persist HWM
        hwm = self._kill_switch_monitor.high_water_mark
        if hwm is not None:
            try:
                self._state_persistence.persist_hwm(hwm)
            except Exception:
                logger.warning("Phase 1: failed to persist HWM", exc_info=True, extra=_DOMAIN)

        # (c) Transition strategies: active → paused. One that was stopped after errors stays so (R97).
        try:
            all_states = self._state_persistence.get_all_states()
        except Exception:
            logger.warning("Phase 1: failed to read strategy states", exc_info=True, extra=_DOMAIN)
            all_states = {}

        for name, state in all_states.items():
            if state == "active":
                try:
                    self._state_persistence.transition_state(name, "paused", reason=SHUTDOWN_PAUSE_REASON)
                except (StateTransitionError, KeyError) as exc:
                    logger.warning(
                        "Phase 1: failed to transition strategy '%s': %s",
                        name,
                        exc,
                        extra=_DOMAIN,
                    )

        # (d) Wait for dispatcher task completion
        if self._dispatcher_task is not None and not self._dispatcher_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._dispatcher_task), timeout=2.0)
            except TimeoutError:
                logger.warning("Phase 1: dispatcher drain timed out after 2s", extra=_DOMAIN)
            except asyncio.CancelledError:
                logger.debug("Phase 1: dispatcher task cancelled", extra=_DOMAIN)

        # (e) Write risk event
        try:
            self._state_persistence.write_risk_event(
                strategy_name="*",
                symbol="*",
                event_type="graceful_shutdown",
                reason=self._reason or "Graceful shutdown initiated",
                severity="INFO",
            )
        except Exception:
            logger.warning("Phase 1: failed to write risk event", exc_info=True, extra=_DOMAIN)

        # (f) Telegram alert
        if self._notifier is not None:
            try:
                position_count = sum(
                    1
                    for symbols in self._ledger.get_all_positions().values()
                    for pos in symbols.values()
                    if pos.quantity != Decimal("0")
                )
                await self._notifier.send_alert(
                    severity="CRITICAL",
                    event_type="shutdown",
                    message=(
                        f"Trading stops ({self._config.ibkr.trading_mode}): "
                        f"{self._reason or f'trigger={self._trigger_source}'}. "
                        f"{position_count} open position(s). Stops and targets stay at IBKR"
                    ),
                )
            except Exception:
                logger.warning("Phase 1: Telegram alert failed", exc_info=True, extra=_DOMAIN)

        # (g) Handle orders per config
        await self._finish_exits()
        if not self._config.shutdown.leave_orders_on_exchange:
            # Cancel all working orders
            try:
                # One by one, because a global cancel would also remove the
                # stops and targets that protect open positions.
                order_ids = self._state_persistence.get_cancellable_order_ids()
                for oid in order_ids:
                    await self._gateway.cancel_order(oid)
                if order_ids:
                    logger.info(
                        "Phase 1: cancelled %d entry orders, stops and targets stay at the broker",
                        len(order_ids),
                        extra=_ORDER_DOMAIN,
                    )
                    # Wait up to 5 seconds for cancel confirmations (within phase budget)
                    await asyncio.sleep(5.0)
            except IBKRConnectionError:
                logger.warning(
                    "Phase 1: gateway disconnected — cannot cancel orders",
                    extra=_ORDER_DOMAIN,
                )
            except Exception:
                logger.warning("Phase 1: order cancellation failed", exc_info=True, extra=_ORDER_DOMAIN)
        else:
            # Log working orders and leave them
            try:
                order_ids = self._state_persistence.get_cancellable_order_ids()
                for oid in order_ids:
                    logger.info(
                        "Phase 1: leaving order %d on exchange (leave_orders_on_exchange=true)",
                        oid,
                        extra=_ORDER_DOMAIN,
                    )
            except Exception:
                logger.warning("Phase 1: failed to log working orders", exc_info=True, extra=_ORDER_DOMAIN)

    async def _finish_exits(self) -> None:
        """Let exits that are under way put back the stop and target of what remains."""
        try:
            await self._execution_manager.finish_position_changes(_FINISH_EXITS_TIMEOUT_SECONDS)
        except Exception:
            logger.warning("Could not wait for exits under way", exc_info=True, extra=_ORDER_DOMAIN)

    async def _phase2_state_persistence(self) -> None:
        """Phase 2: flush state, snapshot, backup, mark clean."""
        phase2_start = time.monotonic()

        # (a) Stop heartbeat (final flush)
        try:
            await self._state_persistence.stop_heartbeat()
        except Exception:
            logger.warning("Phase 2: stop_heartbeat failed", exc_info=True, extra=_DOMAIN)

        # (b) Build snapshot
        trigger = self._trigger_source if self._trigger_source is not None else "signal"
        try:
            snapshot = await self._build_snapshot(trigger_source=trigger)
        except Exception:
            logger.warning("Phase 2: snapshot build failed", exc_info=True, extra=_DOMAIN)
            snapshot = {"error": "snapshot_build_failed"}

        # (c) Write snapshot
        try:
            mode_str = self._mode if self._mode is not None else "full"
            self._state_persistence.write_shutdown_snapshot(snapshot, mode_str, trigger)
            self._snapshot_taken = True
        except Exception:
            logger.warning("Phase 2: snapshot write failed", exc_info=True, extra=_DOMAIN)

        # (d) Create backup
        try:
            self._state_persistence.create_backup()
        except Exception:
            logger.warning("Phase 2: backup creation failed", exc_info=True, extra=_DOMAIN)

        # (e) Mark clean shutdown (only if kill switch not active)
        if not self._kill_switch_event.is_set():
            try:
                self._state_persistence.mark_clean_shutdown()
            except Exception:
                logger.warning("Phase 2: mark_clean_shutdown failed", exc_info=True, extra=_DOMAIN)

        # (f) Handle post-snapshot fills
        if self._post_snapshot_fills > 0:
            phase2_elapsed = time.monotonic() - phase2_start
            phase2_remaining = self._config.shutdown.phase2_timeout_seconds - phase2_elapsed
            if phase2_remaining >= 1.0:
                try:
                    self._state_persistence.flush_positions()
                except Exception:
                    logger.warning(
                        "Phase 2: post-snapshot re-persist failed",
                        exc_info=True,
                        extra=_DOMAIN,
                    )

    async def _phase3_gateway_disconnect(self) -> None:
        """Phase 3: disconnect from TWS."""
        try:
            await self._gateway.disconnect()
        except Exception:
            logger.warning("Phase 3: gateway disconnect failed", exc_info=True, extra=_DOMAIN)
        self._phase3_executed = True

    async def _phase4_final_cleanup(self) -> None:
        """Phase 4: flush logging handlers."""
        import contextlib

        for handler in logging.root.handlers:
            with contextlib.suppress(Exception):
                handler.flush()

    async def run_teardown(self) -> int:
        """Execute the teardown sequence after shutdown_event is set.

        Called from ``live.py`` after the dispatcher exits.

        Returns
        -------
        int
            Exit code: 0 = clean, 2 = budget exhausted.
        """
        # Kill switch active — bail
        if self._kill_switch_event.is_set():
            logger.warning(
                "Kill switch active — skipping graceful teardown",
                extra=_DOMAIN,
            )
            return 0

        # Resolve mode if not set by initiate()
        if self._mode is None:
            self._mode = self._resolve_mode()
            if self._trigger_source is None:
                self._trigger_source = "signal"

        if not self._shutdown_in_progress:
            self._shutdown_in_progress = True

        # Dispatch
        if self._mode == "pause":
            return await self._run_pause()
        return await self._run_full_shutdown()

    async def resume(self) -> bool:  # noqa: PLR0912
        """Resume from pause mode.

        Returns
        -------
        bool
            True if resume succeeded, False if preconditions failed.
        """
        # Step 1: Must be paused
        if not self._is_paused:
            logger.warning("Resume called but system is not paused", extra=_DOMAIN)
            return False

        # Step 2: Kill switch must not be active
        if self._kill_switch_event.is_set():
            logger.error("Resume rejected: kill switch active", extra=_DOMAIN)
            return False

        # Step 3: Gateway must be connected
        if not self._gateway.is_connected:
            logger.error("Resume rejected: Gateway disconnected", extra=_DOMAIN)
            return False

        # Step 4: Atomic re-validation (Req 2.13)
        # Re-check gateway + staleness right before clearing event — no await between
        if not self._gateway.is_connected:
            logger.warning(
                "Resume: gateway disconnected during re-validation — triggering reconnection",
                extra=_DOMAIN,
            )
            return False

        # Staleness check: at least one tick within 2x base bar interval
        if self._last_tick_time_provider is not None:
            try:
                last_tick = self._last_tick_time_provider()
                if last_tick is not None:
                    from src.core.const import BAR_PERIOD_SECONDS

                    base_interval = self._config.data.base_bar_interval
                    staleness_window = BAR_PERIOD_SECONDS.get(base_interval, 300) * 2
                    elapsed = (datetime.now(UTC) - last_tick).total_seconds()
                    if elapsed > staleness_window:
                        logger.warning(
                            "Resume: data stale (%.1fs since last tick, window=%ds) — reconnection needed",
                            elapsed,
                            staleness_window,
                            extra=_DOMAIN,
                        )
                        return False
            except Exception:
                logger.warning("Resume: staleness check failed", exc_info=True, extra=_DOMAIN)

        # Step 5: Create new shutdown event and replace the old one
        new_event = asyncio.Event()
        self._shutdown_event = new_event

        # Step 5a: Update ExecutionManager's reference
        self._execution_manager.set_shutdown_event(new_event)

        # Step 5b: Re-invoke dispatcher with new event
        if self._dispatcher is not None:
            self._dispatcher_task = asyncio.create_task(self._dispatcher.run(new_event))

        # Step 6: Transition paused strategies back to active
        resumed_count = 0
        try:
            all_states = self._state_persistence.get_all_states()
        except Exception:
            logger.warning("Resume: failed to read strategy states", exc_info=True, extra=_DOMAIN)
            all_states = {}

        for name, state in all_states.items():
            if state == "paused":
                try:
                    self._state_persistence.transition_state(name, "active", reason="operator_resume")
                    resumed_count += 1
                except (StateTransitionError, KeyError) as exc:
                    logger.warning(
                        "Resume: failed to transition strategy '%s': %s",
                        name,
                        exc,
                        extra=_DOMAIN,
                    )

        # Step 7: Clear tracking state
        self._shutdown_in_progress = False
        self._is_paused = False
        self._mode = None
        self._trigger_source = None
        self._reason = None

        logger.info(
            "System resumed: %d strategies re-activated",
            resumed_count,
            extra=_DOMAIN,
        )
        return True

    def register_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        """Register SIGINT/SIGTERM handlers on the given event loop.

        On Linux: uses ``loop.add_signal_handler()``.
        On Windows: uses ``signal.signal()`` with
        ``loop.call_soon_threadsafe()``.

        Safe to call once during boot. Idempotent — second call is a
        no-op with WARNING log.
        """
        if self._signal_handlers_registered:
            logger.warning(
                "Signal handlers already registered — ignoring duplicate call",
                extra=_DOMAIN,
            )
            return

        def _handler(signum: int, _frame: Any) -> None:
            """OS signal handler — sets shutdown event via event loop."""
            if self._shutdown_event.is_set():
                logger.warning(
                    "Duplicate shutdown signal received (sig=%s) — ignoring",
                    signum,
                    extra=_DOMAIN,
                )
                return

            self._mode = self._resolve_mode()
            self._trigger_source = "signal"
            self._shutdown_in_progress = True
            loop.call_soon_threadsafe(self._shutdown_event.set)

        if sys.platform == "win32":
            signal.signal(signal.SIGINT, _handler)
            signal.signal(signal.SIGTERM, _handler)
        else:
            loop.add_signal_handler(signal.SIGINT, lambda: _handler(signal.SIGINT, None))
            loop.add_signal_handler(signal.SIGTERM, lambda: _handler(signal.SIGTERM, None))

        self._signal_handlers_registered = True
        logger.info(
            "Signal handlers registered for SIGINT/SIGTERM (platform=%s)",
            sys.platform,
            extra=_DOMAIN,
        )
