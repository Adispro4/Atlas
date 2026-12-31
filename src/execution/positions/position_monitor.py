"""Compares the positions of Atlas with those of IBKR while it runs.

Every 30 seconds, and after each reconnection. The first comparison may see a
fill of our own that is still on its way, so before anything changes all
executions of the day are read, and the positions compared again. What differs
then has changed outside Atlas, and ``outside_changes.py`` takes it over, just
as at the start.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.errors import IBKRError
from src.core.live_api import PositionDifference
from src.execution.state._position_utils import (
    broker_costs,
    compute_net_virtual_positions,
    identity_by_symbol,
    newest_positions,
)
from src.execution.state.outside_changes import Difference


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Mapping

    from src.core.context import LiveContext
    from src.execution.orders.execution import ExecutionManager, VirtualLedger
    from src.execution.state.outside_changes import Occasion, OutsideChanges
    from src.execution.state.state import StatePersistence


__all__: list[str] = ["PositionMonitor"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
_DOMAIN_CORE: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_ZERO = Decimal(0)
_CONSUMER = "position_check"
_EVENT_TYPES: frozenset[str] = frozenset(
    {"position", "position_end", "exec_details", "exec_details_end", "commission_report"}
)
_ANSWER_TIMEOUT_SECONDS: float = 15.0
SETTLE_SECONDS: float = 2.0
"""Between two comparisons, so that all reports of a fill of our own arrive."""
_COMPARISONS = 3
"""How often a difference that keeps changing is looked at again before the next check takes over."""
_FAILURES_TO_REPORT = 3


class PositionMonitor:
    """Checks positions on a timer, and whenever ``check()`` is called."""

    def __init__(  # noqa: PLR0913 - what a check touches
        self,
        *,
        context: LiveContext,
        gateway: Any,
        ledger: VirtualLedger,
        state_persistence: StatePersistence,
        execution_manager: ExecutionManager,
        outside_changes: OutsideChanges,
        kill_switch_event: asyncio.Event,
        shutdown_event: asyncio.Event,
        symbol_adjustment_locks: dict[str, asyncio.Event],
        apply_broker_events: Callable[[], Awaitable[None]],
        learn_symbol: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        """*apply_broker_events* waits until all fills received are in the ledger.

        *learn_symbol* asks IBKR for the trading hours and price steps of a
        symbol that Atlas holds now and did not know, so that it can be closed.
        """
        self._context = context
        self._gateway = gateway
        self._ledger = ledger
        self._state = state_persistence
        self._execution = execution_manager
        self._changes = outside_changes
        self._kill_switch_event = kill_switch_event
        self._shutdown_event = shutdown_event
        self._locks = symbol_adjustment_locks
        self._apply_broker_events = apply_broker_events
        self._learn_symbol = learn_symbol
        self._interval: int = context.config.monitoring.position_poll_interval_sec
        self._policy: str = context.config.risk.reconciliation_policy
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._one_at_a_time = asyncio.Lock()
        self._failures = 0
        self._reported: dict[tuple[str, str], str] = {}
        """Differences that stay, because Atlas may not or cannot take them over. Each is reported once."""

    # ── The timer ────────────────────────────────────────────────────────

    async def run(self) -> None:
        """Check positions regularly until shutdown."""
        while not self._shutdown_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=self._interval)
            if self._must_wait():
                continue
            try:
                await self.check("running")
                self._failures = 0
            except (IBKRError, TimeoutError, sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                await self._report_failure(exc)

    def _must_wait(self) -> bool:
        if self._shutdown_event.is_set() or self._kill_switch_event.is_set() or not self._gateway.is_connected:
            return True
        session = self._state.get_session_state()
        return session is None or session.get("phase") != "operational"

    async def _report_failure(self, error: Exception) -> None:
        """Log every check that failed, and raise the alarm when several have in a row. The next one is tried anyway."""
        self._failures += 1
        text = f"Positions could not be compared with IBKR ({self._failures} times in a row): {error or 'no answer'}"
        logger.warning(text, extra=_DOMAIN)
        if self._failures == _FAILURES_TO_REPORT:
            logger.critical(text, extra=_DOMAIN_CORE)
            self._changes.record("running", "not settled", problem=text)
            await self._changes.alert(text)

    # ── One check ────────────────────────────────────────────────────────

    async def check(self, occasion: Occasion) -> None:
        """Compare positions with IBKR, and take over what differs.

        Raises ``IBKRError`` or ``TimeoutError`` if IBKR does not answer, and
        ``sqlite3.Error`` if a change cannot be saved. Nothing has changed then.
        """
        async with self._one_at_a_time:
            self._events = asyncio.Queue()
            self._gateway.register_consumer(_CONSUMER, self._events, _EVENT_TYPES)
            try:
                paused = await self._check(occasion)
            finally:
                self._gateway.deregister_consumer(_CONSUMER)
            if paused is None:
                return
            check = self._changes.last_check
            for difference in check.differences if check is not None else ():
                if self._learn_symbol is not None:
                    await self._learn_symbol(difference.symbol)
            for name in paused:
                await self._execution.withdraw_entries(name)
            await self._execution.restore_protection()
            if check is not None:
                await self._changes.tell(check)

    async def _check(self, occasion: Occasion) -> list[str] | None:
        """Returns the strategies that were paused, or ``None`` if nothing was changed."""
        found = await self._differences()
        if not found:
            self._reported.clear()
            self._changes.record(occasion, "agreed")
            return None
        with self._locked(symbol for symbol, _currency in found):
            executions: list[dict[str, Any]] = []
            settled: list[Difference] = []
            for _ in range(_COMPARISONS):
                executions = await self._apply_executions()
                await asyncio.sleep(SETTLE_SECONDS)
                again = await self._differences()
                settled = [new for key, new in again.items() if key in found and found[key].delta == new.delta]
                if settled or not again:
                    break
                found = again
            if self._execution.is_killed or self._execution.is_shutting_down:
                return None  # both close or leave positions themselves
            if not settled:
                if not again:
                    self._changes.record(occasion, "agreed")
                return None
            return await self._settle(settled, executions, occasion)

    async def _settle(
        self, differences: list[Difference], executions: list[dict[str, Any]], occasion: Occasion
    ) -> list[str] | None:
        foreign = [item for item in differences if item.currency != self._ledger.currency_of(item.symbol)]
        ours = [item for item in differences if item not in foreign]
        kept, why = foreign, "Atlas trades this symbol in another currency, so close the position in TWS"
        if self._policy == "halt_and_alert":
            kept, why = differences, "Atlas may not change its own figure (risk.reconciliation_policy)"
        new = [item for item in kept if self._reported.get((item.symbol, item.currency)) != str(item)]
        if kept:
            self._reported |= {(item.symbol, item.currency): str(item) for item in kept}
            paused = {item.symbol: self._changes.pause_strategies(item) for item in new}
            check = self._changes.record(
                occasion,
                "not settled",
                [
                    PositionDifference(
                        symbol=item.symbol,
                        atlas=f"{item.atlas.normalize():f}",
                        broker=f"{item.broker.normalize():f}",
                        paused=paused.get(item.symbol, []),
                    )
                    for item in kept
                ],
                problem=why,
                is_new=bool(new),
            )
            if new:
                await self._changes.tell(check)
            for name in dict.fromkeys(name for names in paused.values() for name in names):
                await self._execution.withdraw_entries(name)
        if kept is differences or not ours:
            return None
        return self._changes.take_over(ours, executions, occasion)

    @contextlib.contextmanager
    def _locked(self, symbols: Iterator[str]) -> Iterator[None]:
        """Let no new order start in these symbols until it is clear what is held."""
        locks = {symbol: asyncio.Event() for symbol in symbols}
        self._locks.update(locks)
        try:
            yield
        finally:
            for symbol, lock in locks.items():
                lock.set()
                self._locks.pop(symbol, None)

    # ── Questions to IBKR ────────────────────────────────────────────────

    async def _differences(self) -> Mapping[tuple[str, str], Difference]:
        """What differs now, by symbol and currency."""
        await self._gateway.request_positions()
        events = await self._collect("position_end")
        await self._apply_broker_events()
        physical, costs = newest_positions(events), broker_costs(events)
        virtual = compute_net_virtual_positions(self._ledger, identity_by_symbol(physical, self._ledger.currency_of))
        found = {}
        for identity in physical.keys() | virtual.keys():
            symbol, _sec_type, _exchange, currency = identity
            atlas, broker = virtual.get(identity, _ZERO), physical.get(identity, _ZERO)
            if atlas != broker:
                found[symbol, currency] = Difference(
                    symbol=symbol,
                    currency=currency,
                    atlas=atlas,
                    broker=broker,
                    broker_cost=costs.get(symbol, {}).get(currency),
                )
        return found

    async def _apply_executions(self) -> list[dict[str, Any]]:
        """Read all executions of the day, and put those of our own orders into the ledger. Each counts once."""
        from ibapi.execution import ExecutionFilter

        req_id = self._context.request_id_dispenser.next()
        await self._gateway.request_executions(req_id=req_id, exec_filter=ExecutionFilter())
        events = await self._collect("exec_details_end")
        for event in events:
            if event["type"] == "exec_details":
                self._execution.apply_execution(event)
            elif event["type"] == "commission_report":
                self._execution.apply_commission(event["exec_id"], event["commission"], event["currency"])
        await self._apply_broker_events()
        return events

    async def _collect(self, last: str) -> list[dict[str, Any]]:
        """All events until *last* arrives. Raises ``TimeoutError`` if it does not."""
        events = []
        async with asyncio.timeout(_ANSWER_TIMEOUT_SECONDS):
            while (event := await self._events.get())["type"] != last:
                events.append(event)
        return events
