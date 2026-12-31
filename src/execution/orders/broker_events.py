"""Carries order events from the gateway to the execution manager.

Fills come only from ``exec_details``. IBKR gives each execution an ID, so it
can be applied exactly once, however often it is reported. ``order_status``
updates the order's record and never the ledger.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from src.core.const import FIRST_LIVE_REQUEST_ID


if TYPE_CHECKING:
    from src.execution.orders.execution import ExecutionManager


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_CONSUMER_NAME = "execution"
_EVENT_TYPES: frozenset[str] = frozenset({"order_status", "exec_details", "commission_report", "error"})

_CANCEL_REFUSED_CODES: frozenset[int] = frozenset({135, 136, 161, 10147, 10148})
"""Replies to a cancel request for an order that is no longer working.

``.claude/rules/execution-live.md`` lists 10147 as "OrderId in use". IBKR
documents it as "Order to be canceled was not found"; a reused ID is 103.
"""

_CANCELLED_CODE: int = 202
_SYSTEM_MESSAGE_CODES: range = range(2100, 2170)


class BrokerEventProcessor:
    """Applies broker order events in the order they arrive."""

    def __init__(self, *, gateway: Any, execution_manager: ExecutionManager) -> None:
        self._gateway = gateway
        self._execution_manager = execution_manager
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._running = False
        gateway.register_consumer(_CONSUMER_NAME, self._queue, _EVENT_TYPES)

    async def run(self) -> None:
        """Process events until cancelled."""
        self._running = True
        try:
            while True:
                await self._handle_next()
        finally:
            self._running = False

    async def drain(self) -> None:
        """Return once every event delivered so far has been applied.

        Call it before comparing the ledger with positions that the broker
        reported: the gateway delivers events in order, so any execution
        behind those positions is already in the queue.
        """
        if self._running:
            await self._queue.join()
        else:
            while not self._queue.empty():
                await self._handle_next()

    async def _handle_next(self) -> None:
        event = await self._queue.get()
        try:
            await self._handle(event)
        except Exception:
            # One bad event must not stop the ones after it.
            logger.critical("Could not process broker event: %s", event, exc_info=True, extra=_DOMAIN)
        finally:
            self._queue.task_done()

    async def _handle(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        if kind == "exec_details":
            self._execution_manager.apply_execution(event)
        elif kind == "commission_report":
            self._execution_manager.apply_commission(event["exec_id"], event["commission"], event["currency"])
        elif kind == "order_status":
            await self._handle_status(event)
        elif kind == "error":
            await self._handle_error(event)

    async def _handle_status(self, event: dict[str, Any]) -> None:
        order = self._execution_manager.find_order(
            order_id=event["order_id"], perm_id=event["perm_id"], client_id=event["client_id"]
        )
        if order is not None:
            await self._execution_manager.on_order_status({**event, "order_id": order.order_id})

    async def _handle_error(self, event: dict[str, Any]) -> None:
        order_id = event["req_id"]
        if not 0 < order_id < FIRST_LIVE_REQUEST_ID:
            return  # a connection message, or about a request, whose sender handles it
        order = self._execution_manager.find_order(order_id=order_id)
        if order is None:
            logger.warning("Error for an order Atlas has no record of: %s", event, extra=_DOMAIN)
            return

        code, text = event["error_code"], event["error_string"]
        if code in _CANCEL_REFUSED_CODES and order.perm_id:
            self._execution_manager.on_cancel_refused(order_id, code, text)
            return
        await self._execution_manager.on_error(
            {**event, "order_id": order_id, "strategy_name": order.strategy_name, "symbol": order.symbol}
        )
        is_note = code == _CANCELLED_CODE or code in _SYSTEM_MESSAGE_CODES or "warning" in text.lower()
        if not is_note:
            self._execution_manager.reject_if_never_accepted(order_id, text)
