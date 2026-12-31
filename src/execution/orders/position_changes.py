"""Moves one strategy's position in one symbol from what it is to what it should be.

A larger position opens with a stop and target. A smaller one goes through the
exit procedure: cancel everything working on the position, read it again, send
one exit order no larger than the position, and put the stop and target back
for whatever is left. A reversal closes first and opens after the close has filled.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.alerts import alert
from src.core.order_rules import exit_goal, extends_position, whole_shares
from src.core.precision import to_execution_decimal
from src.execution.orders.execution import OrderResult
from src.execution.orders.risk import BracketPolicy


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from src.core.types import SymbolPriceProvider
    from src.execution.orders.execution import AuditedOrder, ExecutionManager


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_ZERO = Decimal("0")

CANCEL_TIMEOUT_SECONDS: float = 5.0
EXIT_FILL_TIMEOUT_SECONDS: float = 10.0
EXIT_ATTEMPTS: int = 3
OPENING_CUTOFF = timedelta(minutes=5)
"""From this long before the open nothing is sent, because exchanges stop taking and cancelling orders for it."""
OPENING_EXIT_GRACE = timedelta(minutes=5)
"""How long after the open an exit in the opening auction may take before it becomes a normal exit."""
EXIT_THROUGH: Decimal = Decimal("0.01")
"""How far beyond the latest price an exit limit is set, as a fraction."""


@dataclass(frozen=True)
class PositionChange:
    """A wanted position. *target* is signed and in whole shares."""

    strategy_name: str
    contract: Any
    target: Decimal
    last_price: Decimal
    bar_close_time: datetime
    timeframe: str
    bracket_policy: BracketPolicy
    limit_price: Decimal | None = None
    entry_stop: Decimal | None = None
    """The level that the price must reach before an entry fills, if there is one."""
    stop_price: Decimal | None = None
    target_price: Decimal | None = None
    allow_outside_rth: bool = False
    rebalance_id: str | None = None
    strategy_type: str = "single_symbol"
    only_reduce: bool = False
    before_open: bool = False
    """Decided before the open: *last_price* is the last close, and orders go into the opening auction."""
    exit_reason: str = "signal"
    """Why the position gets smaller, if it does. Saved with the order and its fills."""

    @property
    def symbol(self) -> str:
        """Ticker of the instrument."""
        return str(self.contract.symbol)

    @property
    def key(self) -> tuple[str, str]:
        """What the change locks: one strategy's position in one symbol."""
        return self.strategy_name, self.symbol

    @property
    def needs_protection(self) -> bool:
        """Whether positions must have a stop and target at the broker."""
        return self.bracket_policy == "mandatory"


@dataclass(frozen=True)
class Protection:
    """Prices of the stop and target of a position, and the entry they belong to."""

    stop: Decimal
    target: Decimal
    entry_order_id: int


class PositionChanger:
    """Carries out position changes, one at a time for each strategy and symbol."""

    def __init__(self, manager: ExecutionManager, prices: SymbolPriceProvider | None) -> None:
        self._manager = manager
        self._prices = prices
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._exits: dict[tuple[str, str], asyncio.Task[None]] = {}

    async def change(self, change: PositionChange) -> OrderResult:  # noqa: PLR0911 — each refusal has its reason
        """Start the change and return the outcome of its first order.

        An exit goes on in the background after that: it chases the fill,
        restores the stop and target, and opens the other side of a reversal.
        """
        async with self._locks.setdefault(change.key, asyncio.Lock()):
            opens = self._manager.next_open(change.symbol)
            if opens is not None and opens - datetime.now(UTC) < OPENING_CUTOFF:
                return _rejected(change, "too_close_to_the_open")
            if change.key in self._exits:
                return _rejected(change, "position_change_in_progress")
            if not await self._manager.wait_until_symbol_unlocked(*change.key):
                return OrderResult(status="rejected", rejection_reason="symbol_locked_during_external_close_adjustment")

            wanted = change.target
            if change.exit_reason != "operator":  # who names the real size
                scaled = self._manager.sizes.scaled(*change.key, self._held(change), wanted)
                change = replace(change, target=scaled.target)
                self._manager.sizes.remember(*change.key, scaled)
            cleared = await self._clear_working_entries(change)
            if cleared is not None:
                return cleared
            held = self._held(change)
            if held == change.target == _ZERO and wanted != _ZERO:
                return _rejected(change, "half_size_is_less_than_one_share")
            if change.target == held:
                logger.debug("No delta: strategy=%s symbol=%s qty=%s", *change.key, held, extra=_DOMAIN)
                return OrderResult(status="no_delta")
            if extends_position(held, change.target):
                return _rejected(change, "would_increase_position") if change.only_reduce else await self._open(change)
            first_order = self._start_exit(change, held)
        return await asyncio.shield(first_order)

    async def _clear_working_entries(self, change: PositionChange) -> OrderResult | None:
        """Deal with an entry that is still working. Returns the outcome if there is nothing more to do."""
        entries = self._working_entries(change)
        if not entries:
            return None
        if self._held(change) + sum((_signed_remaining(order) for order in entries), _ZERO) == change.target:
            logger.info("Entry already working: strategy=%s symbol=%s", *change.key, extra=_DOMAIN)
            return OrderResult(status="no_delta")
        if not await self._cancel_entries(change, entries):
            return _rejected(change, "entry_cancel_not_confirmed")
        return None

    def _start_exit(self, change: PositionChange, held: Decimal) -> asyncio.Future[OrderResult]:
        """Start the exit procedure and return a future for the outcome of its first order."""
        first_order: asyncio.Future[OrderResult] = asyncio.get_running_loop().create_future()
        goal = exit_goal(held, change.target)
        # Ask the gate before touching the stop and target: a refused exit leaves them alone.
        gate_result = self._manager.check_risk(
            change, action=_action(goal - held), quantity=abs(goal - held), limit_price=None, is_exit=True
        )
        refused = self._manager.refusal(gate_result)
        if refused is not None:
            first_order.set_result(refused)
            return first_order
        task = asyncio.create_task(self._exit_then_open(change, goal, first_order), name=f"exit_{change.symbol}")
        self._exits[change.key] = task
        task.add_done_callback(lambda _task: self._exits.pop(change.key, None))
        return first_order

    async def wait_for_exits(self, strategy_name: str, symbols: Iterable[str]) -> None:
        """Wait until the exits of these positions have filled or given up."""
        running = {self._exits[key] for symbol in symbols if (key := (strategy_name, symbol)) in self._exits}
        if running:
            await asyncio.wait(running)

    async def finish(self, timeout: float) -> None:
        """Wait for running exits. Once shutdown starts they stop trying and restore the stop and target."""
        running = set(self._exits.values())
        if running:
            _done, unfinished = await asyncio.wait(running, timeout=timeout)
            for task in unfinished:
                logger.critical(
                    "Shutdown did not wait for %s. Check its stop and target.", task.get_name(), extra=_DOMAIN
                )

    async def withdraw_entries(self, strategy_name: str, *, needs_protection: bool) -> list[str]:
        """Cancel everything that would open or add to a position of the strategy.

        Make sure first that the risk gate refuses its new entries. Returns
        the symbols for which IBKR did not confirm that nothing opens any more.
        """
        policy = BracketPolicy.MANDATORY if needs_protection else BracketPolicy.EXEMPT
        left: list[str] = []
        for symbol in sorted({order.symbol for order in self._manager.working_orders(strategy_name)}):
            change = self._as_it_is(strategy_name, symbol, policy)
            async with self._locks.setdefault(change.key, asyncio.Lock()):

                def sent(change: PositionChange = change) -> bool:
                    return all(order.status != "PENDING_SUBMIT" for order in self._working_entries(change))

                # IBKR does not know an order yet that is only being sent, and would send it after the cancel.
                if not await self._manager.wait_for_orders(sent, CANCEL_TIMEOUT_SECONDS):
                    left.append(symbol)
                    continue
                entries = self._working_entries(change)
                if entries and not await self._cancel_entries(change, entries):
                    left.append(symbol)
        return left

    def _as_it_is(self, strategy_name: str, symbol: str, policy: BracketPolicy) -> PositionChange:
        """The position as it is, as the wanted one."""
        position = self._manager.ledger.get_position(strategy_name, symbol)
        return PositionChange(
            strategy_name=strategy_name,
            contract=self._manager.contract(symbol),
            target=position.quantity,
            last_price=position.avg_entry_price,
            bar_close_time=datetime.now(UTC),
            timeframe="1 day",
            bracket_policy=policy,
        )

    async def restore_protection(self, exempt: Collection[str]) -> set[str]:
        """Check that every position has stops and targets for exactly its size, and repair those that do not.

        Exits left over from a crash are cancelled first. Returns the
        strategies that still have a position without a stop.
        """
        unprotected: set[str] = set()
        ledger = self._manager.ledger
        held = {(name, symbol) for name, positions in ledger.get_all_positions().items() for symbol in positions}
        ordered = {(order.strategy_name, order.symbol) for order in self._manager.working_orders()}
        for strategy_name, symbol in sorted(held | ordered):
            if strategy_name in exempt:
                continue
            change = self._as_it_is(strategy_name, symbol, BracketPolicy.MANDATORY)
            async with self._locks.setdefault(change.key, asyncio.Lock()):
                if change.key not in self._exits and not await self._repair(change):
                    unprotected.add(strategy_name)
        return unprotected

    async def _repair(self, change: PositionChange) -> bool:
        protection = self.current_protection(change) or self._last_protection(change)
        if not self._working_entries(change):
            closers = self._manager.working_orders(*change.key)
            stops = sum((abs(_signed_remaining(o)) for o in closers if o.order_type == "STP"), _ZERO)
            targets = sum((abs(_signed_remaining(o)) for o in closers if o.order_type == "LMT"), _ZERO)
            too_many = stops > abs(self._held(change))
            if too_many or stops != targets or any(not o.parent_id for o in closers):
                logger.warning(
                    "Replacing the orders on %s of %s: they do not match its position of %s",
                    change.symbol,
                    change.strategy_name,
                    self._held(change),
                    extra=_DOMAIN,
                )
                if not await self._cancel(closers):
                    logger.critical("Their cancel was not confirmed. Check them in TWS.", extra=_DOMAIN)
                    return False
        return await self.protect(change, protection)

    # ── Opening ──────────────────────────────────────────────────────────

    async def _open(self, change: PositionChange) -> OrderResult:
        delta = change.target - self._held(change)
        action = _action(delta)
        limit_price = self._manager.entry_price(change, action)
        gate_result = self._manager.check_risk(
            change, action=action, quantity=abs(delta), limit_price=limit_price, is_exit=False
        )
        refused = self._manager.refusal(gate_result)
        if refused is not None:
            return refused
        quantity = whole_shares(gate_result.final_quantity)
        if quantity <= _ZERO:
            return _rejected(change, "less_than_one_share")
        return await self._manager.submit_entry(change, action, quantity, limit_price, gate_result)

    # ── Closing and reducing ─────────────────────────────────────────────

    async def _exit_then_open(self, change: PositionChange, goal: Decimal, first_order: asyncio.Future[Any]) -> None:
        try:
            reached = await self._exit(change, goal, first_order)
            if reached and change.target != goal and not self._must_stop():
                result = await self._open(change)
                logger.info(
                    "Reversal: strategy=%s symbol=%s closed, opening order %s %s",
                    *change.key,
                    result.status,
                    result.rejection_reason or "",
                    extra=_DOMAIN,
                )
        except Exception:
            logger.critical(
                "Exit failed: strategy=%s symbol=%s", *change.key, exc_info=True, extra=_DOMAIN | _exit_alert(change)
            )
        finally:
            if not first_order.done():
                first_order.set_result(_rejected(change, "exit_not_sent"))

    async def _exit(self, change: PositionChange, goal: Decimal, first_order: asyncio.Future[Any]) -> bool:
        """Bring the position to *goal*. Returns whether it got there."""
        protection = self._protection(change, goal)
        if not await self._cancel(self._manager.working_orders(*change.key)):
            if not self._manager.is_killed:
                logger.critical(
                    "No exit sent: IBKR did not confirm in %.0f s that the orders on %s of %s are cancelled",
                    CANCEL_TIMEOUT_SECONDS,
                    change.symbol,
                    change.strategy_name,
                    extra=_DOMAIN | _exit_alert(change),
                )
                await self.protect(change, protection)
            if not first_order.done():
                first_order.set_result(_rejected(change, "cancel_not_confirmed"))
            return False

        try:
            opens = self._manager.next_open(change.symbol)
            for _attempt in range(EXIT_ATTEMPTS if opens is None else EXIT_ATTEMPTS + 1):
                quantity = goal - self._held(change)
                if self._must_stop() or not self._still_exiting(change, goal):
                    break
                result = await self._send_exit(change, quantity, in_auction=opens is not None)
                if not first_order.done():
                    first_order.set_result(result)
                if result.status != "submitted":
                    break
                if not await self._filled_or_cancelled(result.order_id or 0, opens):
                    break
                opens = None
            if not first_order.done():
                # The stop or target filled while it was being cancelled.
                first_order.set_result(OrderResult(status="no_delta"))
        except asyncio.CancelledError:
            raise  # the process is ending and the broker connection with it
        except Exception:
            logger.critical(
                "Exit failed: strategy=%s symbol=%s", *change.key, exc_info=True, extra=_DOMAIN | _exit_alert(change)
            )

        if self._still_exiting(change, goal) and not self._manager.is_killed:
            logger.critical(
                "Exit incomplete: strategy=%s still holds %s %s, wanted %s",
                change.strategy_name,
                self._held(change),
                change.symbol,
                goal,
                extra=_DOMAIN
                | alert(
                    "exit_failed",
                    change.strategy_name,
                    text=f"It still holds {self._held(change)} {change.symbol} and wanted {goal}. Check it in TWS.",
                ),
            )
        await self.protect(change, protection)
        return not self._still_exiting(change, goal)

    async def _send_exit(self, change: PositionChange, quantity: Decimal, *, in_auction: bool) -> OrderResult:
        limit_price = None
        if not in_auction:
            limit_price = self._manager.round_price(
                change.symbol, self._price(change) * (1 + EXIT_THROUGH if quantity > _ZERO else 1 - EXIT_THROUGH)
            )
        action = _action(quantity)
        gate_result = self._manager.check_risk(
            change, action=action, quantity=abs(quantity), limit_price=limit_price, is_exit=True
        )
        refused = self._manager.refusal(gate_result)
        if refused is not None:
            return refused
        return await self._manager.submit_exit(change, action, abs(quantity), limit_price, gate_result)

    async def _filled_or_cancelled(self, order_id: int, opens: datetime | None) -> bool:
        """Wait for the exit to fill, else cancel it. ``False`` if a new exit must not be sent.

        *opens* is the time of the auction that the exit waits for, if any.
        """
        give_up_at = opens + OPENING_EXIT_GRACE if opens is not None else None
        await self._manager.wait_for_orders(
            lambda: (
                self._must_stop()
                or self._manager.is_settled(order_id)
                or (give_up_at is not None and datetime.now(UTC) >= give_up_at)
            ),
            EXIT_FILL_TIMEOUT_SECONDS if give_up_at is None else math.inf,
        )
        order = self._manager.find_order(order_id=order_id)
        if order is None or order.status == "REJECTED":
            return False
        if self._manager.is_settled(order_id):
            return True
        if await self._cancel([order]):
            return True
        if not self._manager.is_killed:
            logger.critical(
                "Exit order %d of %s in %s did not fill and its cancel was not confirmed",
                order_id,
                order.strategy_name,
                order.symbol,
                extra=_DOMAIN | alert("exit_failed", order.strategy_name),
            )
        return False

    # ── Stops and targets ────────────────────────────────────────────────

    def _protection(self, change: PositionChange, goal: Decimal) -> Protection | None:
        """Prices for the stop and target of what remains after an exit.

        They come from the change if it keeps part of the position, and
        otherwise from the newest stop and target already at the broker.
        """
        current = self.current_protection(change)
        stop, target = change.stop_price, change.target_price
        if goal != _ZERO and change.needs_protection and stop is not None and target is not None:
            price = self._price(change)
            if (stop < price < target) if goal > _ZERO else (target < price < stop):
                return Protection(stop, target, current.entry_order_id if current else -1)
        return current

    def current_protection(self, change: PositionChange) -> Protection | None:
        """The newest stop and target working for a position."""
        stops: dict[int, Decimal] = {}
        targets: dict[int, Decimal] = {}
        for order in self._manager.working_orders(*change.key):
            if order.parent_id and order.order_type == "STP" and order.aux_price:
                stops[order.parent_id] = to_execution_decimal(order.aux_price)
            elif order.parent_id and order.order_type == "LMT" and order.limit_price:
                targets[order.parent_id] = to_execution_decimal(order.limit_price)
        newest = max(stops.keys() & targets.keys(), default=None)
        return Protection(stops[newest], targets[newest], newest) if newest is not None else None

    def _last_protection(self, change: PositionChange) -> Protection | None:
        """The newest stop and target that a position ever had, for when none is working."""
        closing = _action(-self._held(change))
        stop = target = None
        for order in self._manager.past_protection(*change.key):
            if order.action != closing:
                continue
            if order.order_type == "STP" and stop is None and order.aux_price:
                stop = to_execution_decimal(order.aux_price)
            elif order.order_type == "LMT" and target is None and order.limit_price:
                target = to_execution_decimal(order.limit_price)
            if stop is not None and target is not None:
                return Protection(stop, target, order.parent_id or -1)
        return None

    async def protect(self, change: PositionChange, protection: Protection | None) -> bool:
        """Make sure stops cover the whole position. Returns whether they do."""
        held = self._held(change)
        if held == _ZERO or self._manager.is_killed or self._manager.is_dry_run:
            return True
        closing = "SELL" if held > _ZERO else "BUY"
        covered = sum(
            (
                abs(_signed_remaining(order))
                for order in self._manager.working_orders(*change.key)
                if order.action == closing and order.order_type == "STP" and order.parent_id  # else a stop entry
            ),
            _ZERO,
        )
        missing = abs(held) - covered
        if missing <= _ZERO:
            return True
        if protection is None:
            if change.needs_protection:
                logger.critical(
                    "%s of %s in %s has no stop, and its price is not known. Set one in TWS or close the position.",
                    missing,
                    change.symbol,
                    change.strategy_name,
                    extra=_DOMAIN | alert("position_without_stop", change.strategy_name),
                )
            return not change.needs_protection
        gate_result = self._manager.check_risk(
            change, action=closing, quantity=missing, limit_price=None, is_exit=True, allow_outside_rth=True
        )
        result = self._manager.refusal(gate_result)
        if result is None:
            result = await self._manager.submit_protection(change, closing, missing, protection, gate_result)
        if result.status == "submitted":
            logger.info(
                "Stop %s and target %s placed for %s %s of %s",
                protection.stop,
                protection.target,
                missing,
                change.symbol,
                change.strategy_name,
                extra=_DOMAIN,
            )
            return True
        logger.critical(
            "%s of %s in %s has no stop: %s",
            missing,
            change.symbol,
            change.strategy_name,
            result.rejection_reason or result.status,
            extra=_DOMAIN | alert("position_without_stop", change.strategy_name),
        )
        return False

    # ── Helpers ──────────────────────────────────────────────────────────

    def _held(self, change: PositionChange) -> Decimal:
        return self._manager.ledger.get_position(*change.key).quantity

    def _price(self, change: PositionChange) -> Decimal:
        latest = self._prices.get_last_price(change.symbol) if self._prices is not None else None
        return latest if latest is not None else change.last_price

    def _must_stop(self) -> bool:
        return self._manager.is_killed or self._manager.is_shutting_down

    def _still_exiting(self, change: PositionChange, goal: Decimal) -> bool:
        """Whether the position is still on the far side of *goal*."""
        held = self._held(change)
        return abs(held) > abs(goal) and held * goal >= _ZERO

    def _working_entries(self, change: PositionChange) -> list[AuditedOrder]:
        """Orders that would open or add to the position."""
        held = self._held(change)
        return [
            order
            for order in self._manager.working_orders(*change.key)
            if not order.parent_id and _signed_remaining(order) * held >= _ZERO
        ]

    async def _cancel_entries(self, change: PositionChange, entries: list[AuditedOrder]) -> bool:
        """Cancel entries with their stops and targets, and protect what they had already bought."""
        protection = self.current_protection(change)
        ids = {entry.order_id for entry in entries}
        attached = [order for order in self._manager.working_orders(*change.key) if order.parent_id in ids]
        cancelled = await self._cancel([*entries, *attached])
        if not cancelled:
            logger.critical(
                "Entry of %s in %s is still working: IBKR did not confirm its cancel",
                *change.key,
                extra=_DOMAIN,
            )
        await self.protect(change, protection)
        return cancelled

    async def _cancel(self, orders: list[AuditedOrder]) -> bool:
        """Cancel orders and wait until none can fill any more and all fills are in the ledger."""
        if not orders:
            return not self._manager.is_killed
        ids = [order.order_id for order in orders]
        if not await self._manager.cancel_orders(ids):
            return False
        return (
            await self._manager.wait_for_orders(
                lambda: self._manager.is_killed or all(self._manager.is_settled(order_id) for order_id in ids),
                CANCEL_TIMEOUT_SECONDS,
            )
            and not self._manager.is_killed
        )


def _action(quantity: Decimal) -> str:
    return "BUY" if quantity > _ZERO else "SELL"


def _signed_remaining(order: AuditedOrder) -> Decimal:
    remaining = to_execution_decimal(order.quantity - order.filled_qty)
    return remaining if order.action == "BUY" else -remaining


def _exit_alert(change: PositionChange) -> dict[str, Any]:
    text = f"Closing {change.symbol} failed. It may still be open. Check it in TWS."
    return alert("exit_failed", change.strategy_name, text=text)


def _rejected(change: PositionChange, reason: str) -> OrderResult:
    logger.warning("Not sent: strategy=%s symbol=%s reason=%s", *change.key, reason, extra=_DOMAIN)
    return OrderResult(status="rejected", rejection_reason=reason)
