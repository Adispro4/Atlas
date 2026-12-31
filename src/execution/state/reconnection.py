"""Catches up with the broker after the connection was lost and came back."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import TYPE_CHECKING, Any

from src.core.errors import IBKRError


if TYPE_CHECKING:
    from src.execution.orders.execution import ExecutionManager
    from src.execution.orders.risk import DailyCircuitBreaker
    from src.execution.positions.position_monitor import PositionMonitor
    from src.execution.state.reconciliation import BootReconciler


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_TWS_LINK_RESTORED_CODES: frozenset[int] = frozenset({1101, 1102})
"""TWS lost and regained its own link to IBKR, while our connection to TWS stayed up."""

_ATTEMPTS: int = 3


async def watch_reconnections(
    *,
    gateway: Any,
    reconciler: BootReconciler,
    position_monitor: PositionMonitor | None,
    execution_manager: ExecutionManager,
    daily_breaker: DailyCircuitBreaker,
) -> None:
    """Recheck orders, fills, positions, stops and targets after every reconnection, until cancelled."""
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    gateway.register_consumer("reconnection_watch", events, frozenset({"reconnection_complete", "error"}))
    try:
        while True:
            event = await events.get()
            link_restored = event["type"] == "error"
            if link_restored and event["error_code"] not in _TWS_LINK_RESTORED_CODES:
                continue
            logger.info("Connection restored. Checking orders, fills and stops.", extra=_DOMAIN)
            for attempt in range(1, _ATTEMPTS + 1):
                try:
                    if link_restored:
                        await gateway.request_account_updates()  # TWS may have dropped the subscription
                    await reconciler.recheck_orders()
                    if position_monitor is not None:
                        await position_monitor.check("reconnection")
                    await daily_breaker.cancel_entries_if_halted()
                    await execution_manager.withdraw_entries_of_paused()
                    await execution_manager.restore_protection()
                    break
                except (IBKRError, TimeoutError, sqlite3.Error):
                    logger.critical("Check %d after reconnecting failed", attempt, exc_info=True, extra=_DOMAIN)
                    if not gateway.is_connected:
                        break  # lost again, and the next reconnection repeats the check
    finally:
        gateway.deregister_consumer("reconnection_watch")
