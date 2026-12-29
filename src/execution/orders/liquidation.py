"""What the kill switch does with open positions: cancel everything, close everything, chase the fills."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from src.execution.orders.execution import ExecutionManager, VirtualPosition


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_ZERO = Decimal("0")

SUBMIT_TIMEOUT_SECONDS: float = 5.0
"""Within this time every liquidation order is at the broker."""
CANCEL_WAIT_SECONDS: float = 2.0
"""Longest wait for confirmed cancels. A stop that fills meanwhile must not be sold twice."""
STEP_SECONDS: float = 5.0
"""How long an order may work before its limit moves further from the market."""


@dataclass
class _Sent:
    order_id: int
    strategy_name: str
    position: VirtualPosition
    contract: Any
    order: Any


class Liquidation:
    """One liquidation of every position in the ledger."""

    def __init__(self, manager: ExecutionManager, gateway: Any, steps_pct: list[float]) -> None:
        self._manager = manager
        self._gateway = gateway
        self._steps = [Decimal(str(pct)) / 100 for pct in steps_pct]
        self._sent: list[_Sent] = []

    async def run(self) -> None:
        """Close every position, and report what is still open at the end. Never raises."""
        try:
            async with asyncio.timeout(SUBMIT_TIMEOUT_SECONDS):
                if await self._cancel_everything():
                    await self._send_orders()
        except TimeoutError:
            logger.critical("Emergency: not every order was sent in %.0f s", SUBMIT_TIMEOUT_SECONDS, extra=_DOMAIN)
        try:
            await self._chase_fills()
        except Exception:
            logger.critical("Emergency: could not follow the liquidation orders", exc_info=True, extra=_DOMAIN)
        self._report()

    async def _cancel_everything(self) -> bool:
        try:
            await self._gateway.request_emergency_global_cancel()
        except Exception:
            logger.critical("Emergency: global cancel FAILED, aborting liquidation", exc_info=True, extra=_DOMAIN)
            return False
        logger.critical("Emergency: global cancel sent", extra=_DOMAIN)
        try:
            working = [order.order_id for order in self._manager.working_orders()]
            confirmed = await self._manager.wait_for_orders(
                lambda: all(self._manager.is_settled(order_id) for order_id in working), CANCEL_WAIT_SECONDS
            )
        except sqlite3.Error:
            logger.critical("Emergency: audit database unreadable", exc_info=True, extra=_DOMAIN)
            return True
        if not confirmed:
            logger.critical("Emergency: cancels not confirmed, liquidating anyway", extra=_DOMAIN)
        return True

    async def _send_orders(self) -> None:
        for strategy_name, positions in self._manager.ledger.get_all_positions().items():
            for position in positions.values():
                if position.quantity == _ZERO:
                    continue
                try:
                    await self._send(strategy_name, position)
                except Exception:
                    logger.critical(
                        "Emergency order FAILED: strategy=%s symbol=%s",
                        strategy_name,
                        position.symbol,
                        exc_info=True,
                        extra=_DOMAIN,
                    )

    async def _send(self, strategy_name: str, position: VirtualPosition) -> None:
        order_id = self._manager.allocate_emergency_order_id()
        action = "SELL" if position.quantity > _ZERO else "BUY"
        # While the market is closed nobody moves the limit, so it starts at the last step.
        through = self._steps[0] if self._manager.is_market_open(position.symbol) else self._steps[-1]
        contract, order = self._manager.build_emergency_order(position, action, abs(position.quantity), through)
        self._manager.record_emergency_order(order_id, strategy_name, position, order)
        await self._gateway.place_emergency_order(order_id, contract, order)
        self._sent.append(_Sent(order_id, strategy_name, position, contract, order))
        logger.critical(
            "Emergency order submitted: order_id=%d strategy=%s symbol=%s action=%s qty=%s",
            order_id,
            strategy_name,
            position.symbol,
            action,
            abs(position.quantity),
            extra=_DOMAIN,
        )

    async def _chase_fills(self) -> None:
        """Wait for the fills. After each step, move the limits of what is still open further from the market."""
        for through in [*self._steps[1:], None]:
            chased = [sent for sent in self._sent if self._manager.is_market_open(sent.position.symbol)]
            if not chased or await self._manager.wait_for_orders(
                lambda chased=chased: all(self._is_settled(sent) for sent in chased),  # type: ignore[misc]
                STEP_SECONDS,
            ):
                return
            if through is None:
                return
            for sent in chased:
                if self._is_settled(sent):
                    continue
                try:
                    await self._move_limit(sent, through)
                except Exception:
                    logger.critical(
                        "Emergency: limit of order %d not moved", sent.order_id, exc_info=True, extra=_DOMAIN
                    )

    def _is_settled(self, sent: _Sent) -> bool:
        """An order that the audit database does not know counts as working: changing a filled order does nothing."""
        try:
            return self._manager.find_order(order_id=sent.order_id) is not None and self._manager.is_settled(
                sent.order_id
            )
        except sqlite3.Error:
            return False

    async def _move_limit(self, sent: _Sent, through: Decimal) -> None:
        quantity = Decimal(str(sent.order.totalQuantity))
        _contract, order = self._manager.build_emergency_order(sent.position, sent.order.action, quantity, through)
        self._manager.record_emergency_limit(sent.order_id, order)
        # The same order ID changes the working order, so it cannot fill twice.
        await self._gateway.place_emergency_order(sent.order_id, sent.contract, order)
        sent.order = order

    def _report(self) -> None:
        still_open = [
            f"{strategy_name}/{symbol} {position.quantity}"
            for strategy_name, positions in self._manager.ledger.get_all_positions().items()
            for symbol, position in positions.items()
            if position.quantity != _ZERO
        ]
        logger.critical(
            "Emergency liquidation at %s: %d orders sent, positions still open: %s",
            datetime.now(UTC).isoformat(timespec="seconds"),
            len(self._sent),
            f"{still_open}. Their orders keep working at the broker. Check them in TWS" if still_open else "none",
            extra=_DOMAIN,
        )
