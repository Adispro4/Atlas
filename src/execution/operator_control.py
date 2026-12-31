"""What the operator can do to a running trading process, besides closing positions.

The API in ``src/dashboard/live_api.py`` calls this. Every method runs in the
asyncio thread, one command at a time. A command that is not carried out
raises ``CommandRefusedError`` with the reason in plain English.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from src.core.const import ORPHAN_STRATEGY_NAME
from src.core.drift import DRIFT_PAUSE
from src.core.errors import StateError, StateTransitionError
from src.core.live_api import (
    AccountValues,
    CommandRefusedError,
    HeldPosition,
    LiveState,
    NextRun,
    StrategyStatus,
    UnknownStrategyError,
)
from src.execution.orchestration.release_loader import rebuilt
from src.execution.orchestration.run_window import window_end
from src.execution.state.drift_records import DriftRecords
from src.execution.state.trade_prices import enter_price


if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from decimal import Decimal

    from src.core.config import SystemConfig
    from src.core.drift import DriftAnswer
    from src.execution.orchestration.release_loader import LoadedReleases
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orders.execution import AuditedOrder, ExecutionManager, VirtualPosition
    from src.execution.orders.prices import PriceBook
    from src.execution.orders.risk import DailyCircuitBreaker
    from src.execution.shutdown import ShutdownManager
    from src.execution.state.connection import ConnectionWatch
    from src.execution.state.outside_changes import OutsideChanges
    from src.execution.state.state import StatePersistence, StrategyRecord


__all__: list[str] = ["OperatorControl", "StrategyRunner"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

PAUSED_BY_OPERATOR = "paused by the operator"
REMOVED_BY_OPERATOR = "removed by the operator"
NO_STOP = "position_without_stop"
_START_TIMEOUT_SECONDS: float = 25.0
"""Shorter than the wait of the dashboard and of the command line, so that they get an answer."""


class StrategyRunner(Protocol):
    """The part of Atlas that asks strategies what they want."""

    @property
    def ready(self) -> bool:
        """Whether it has started its strategies, so that one of them can be started or stopped alone."""
        ...

    def serves(self, strategy_name: str) -> bool:
        """Whether this is where the strategy runs."""
        ...

    def runs(self, strategy_name: str) -> bool:
        """Whether the strategy is asked on the days when it is due."""
        ...

    async def start(self, strategy_name: str) -> bool:
        """Start one that does not run. Returns whether it runs now."""
        ...

    async def drop(self, strategy_name: str) -> None:
        """Stop asking it until it is started again."""
        ...


class OperatorControl:
    """State and commands of one trading process."""

    def __init__(  # noqa: PLR0913 - the parts of Atlas that commands reach
        self,
        *,
        config: SystemConfig,
        releases: LoadedReleases,
        runners: Sequence[StrategyRunner],
        state: StatePersistence,
        execution_manager: ExecutionManager,
        shutdown_manager: ShutdownManager,
        daily_breaker: DailyCircuitBreaker,
        connection: ConnectionWatch,
        schedules: Collection[MorningSchedule],
        outside_changes: OutsideChanges,
        prices: PriceBook,
    ) -> None:
        self._config = config
        self._releases = releases
        self._runners = runners
        self._state = state
        self._execution = execution_manager
        self._shutdown = shutdown_manager
        self._daily_breaker = daily_breaker
        self._connection = connection
        self._schedules = schedules
        self._changes = outside_changes
        self._drift = DriftRecords(state.get_connection())
        self._prices = prices
        self._started_at = datetime.now(UTC)
        self._one_at_a_time = asyncio.Lock()

    # ── State ────────────────────────────────────────────────────────────

    def state(self) -> LiveState:
        """The process as it is now."""
        now = datetime.now(UTC)
        status = "stopping" if self._shutdown.shutdown_in_progress else "running"
        return LiveState(
            mode=self._config.ibkr.trading_mode,
            pid=os.getpid(),
            started_at=self._started_at,
            status="kill switch" if self._execution.is_killed else status,  # type: ignore[arg-type]
            connection=self._connection.status(),
            halted_today=self._daily_breaker.is_halted,
            next_runs=self.next_runs(now),
            busy_until=window_end(self._config, self._releases.markets, now),
            strategies=self._strategies(),
            last_check=self._changes.last_check,
            last_difference=self._changes.last_with_differences,
            account=self._account_values(),
        )

    def _account_values(self) -> AccountValues | None:
        """The figures of IBKR for the account, once the main ones are there."""
        prices = self._prices
        if prices.broker_net_liquidation is None or prices.account_currency is None or prices.account_values_at is None:
            return None
        margin = {name: f"{value:f}" for name, value in prices.margin.items()}
        return AccountValues(
            at=prices.account_values_at,
            currency=prices.account_currency,
            net_liquidation=f"{prices.broker_net_liquidation:f}",
            cash={currency: f"{amount:f}" for currency, amount in sorted(prices.cash.items())},
            available_funds=margin.get("AvailableFunds"),
            excess_liquidity=margin.get("ExcessLiquidity"),
            initial_margin=margin.get("InitMarginReq"),
            maintenance_margin=margin.get("MaintMarginReq"),
        )

    def next_runs(self, now: datetime) -> list[NextRun]:
        """The next morning run of each market in which a release trades, first one first."""
        used = {market.name for market in self._releases.markets}
        runs = [
            NextRun(city=schedule.market.city, at=schedule.upcoming_run(now))
            for schedule in self._schedules
            if schedule.market.name in used
        ]
        return sorted(runs, key=lambda run: run.at)

    def next_run_in_words(self, now: datetime) -> str | None:
        """The next morning run with its place and time there, or ``None`` if no release trades."""
        used = {market.name for market in self._releases.markets}
        runs = [
            (schedule.upcoming_run(now), schedule.market)
            for schedule in self._schedules
            if schedule.market.name in used
        ]
        if not runs:
            return None
        at, market = min(runs, key=lambda run: run[0])
        return f"in {market.city} on {at.astimezone(market.zone):%d %B at %H:%M} local time"

    def _strategies(self) -> list[StrategyStatus]:
        """Those of the portfolio in its order, then others that still hold something."""
        records = self._state.strategy_records()
        orders: dict[str, list[AuditedOrder]] = {}
        for order in self._execution.working_orders():
            if not order.parent_id:
                orders.setdefault(order.strategy_name, []).append(order)
        held = {
            name: [self._held(symbol, position) for symbol, position in positions.items() if position.quantity]
            for name, positions in self._execution.ledger.get_all_positions().items()
        }
        names = dict.fromkeys([*self._releases.trading, *self._releases.refused])
        names |= dict.fromkeys(name for name in sorted({*held, *orders}) if held.get(name) or orders.get(name))
        return [self._status(name, records.get(name), held.get(name, []), len(orders.get(name, []))) for name in names]

    def _held(self, symbol: str, position: VirtualPosition) -> HeldPosition:
        last_price = self._prices.get_last_price(symbol)
        return HeldPosition(
            symbol=symbol,
            quantity=f"{position.quantity.normalize():f}",
            avg_entry_price=str(position.avg_entry_price),
            currency=self._execution.ledger.currency_of(symbol),
            last_price=None if last_price is None else f"{last_price:f}",
        )

    def _status(
        self, name: str, record: StrategyRecord | None, positions: list[HeldPosition], working_orders: int
    ) -> StrategyStatus:
        item = self._releases.trading.get(name)
        refused = self._releases.refused.get(name)
        state, reason = (record.state, record.reason) if record is not None else ("not_started", None)
        if name == ORPHAN_STRATEGY_NAME:
            state, reason = "no_strategy", "IBKR holds this, but no strategy of Atlas bought it"
        elif item is None:
            state, reason = "refused", refused or "it is not in the portfolio of this account"
        return StrategyStatus(
            name=name,
            state=state,
            running=any(runner.runs(name) for runner in self._runners),
            reason=reason,
            since=record.since if record is not None else None,
            release_id=item.release.release_id if item is not None else None,
            kind=item.release.form.kind if item is not None else None,
            symbols=list(item.release.form.symbols) if item is not None else [],
            no_entries=item.no_entries if item is not None else None,
            times_stopped=record.times_stopped if record is not None else 0,
            needs_confirmation=record is not None and record.state == "disabled",
            positions=positions,
            working_orders=working_orders,
        )

    # ── Commands ─────────────────────────────────────────────────────────

    async def pause(self, name: str) -> str:
        """Let a strategy open nothing any more. Its stop-loss, target and closing rule go on."""
        async with self._one_at_a_time:
            self._check(name)
            text = await self._pause(name, PAUSED_BY_OPERATOR)
            logger.info("Operator paused '%s'", name, extra=_DOMAIN)
            return text

    async def resume(self, name: str, *, cause_solved: bool = False) -> str:
        """Let a strategy trade again that is paused, was stopped after errors, or was removed in this session."""
        async with self._one_at_a_time:
            self._check(name)
            return await self._resume(name, cause_solved=cause_solved)

    async def answer_drift(self, name: str, prompt_id: int, answer: DriftAnswer, note: str = "") -> str:
        """Save what the operator decided after a prompt of the drift check, and do it.

        ``keep`` needs a *note*, and resumes a strategy that the check has
        paused. ``change`` changes nothing by itself.
        """
        async with self._one_at_a_time:
            self._check(name)
            if self._drift.open_prompt(name) != prompt_id:
                msg = f"This question about '{name}' is no longer open. Load the page again"
                raise CommandRefusedError(msg)
            note = note.strip()
            record = self._state.strategy_records().get(name)
            if answer == "pause":
                text = await self._pause(name, PAUSED_BY_OPERATOR)
            elif answer == "change":
                text = f"Change '{name}' in the builder, then test and promote it again"
                if record is not None and record.state == "active":
                    text += ". It goes on trading as it is until you pause it or start the new release"
            elif not note:
                msg = f"Write down why '{name}' keeps trading, so that you can check it later"
                raise CommandRefusedError(msg)
            elif record is not None and record.state == "paused" and (record.reason or "").startswith(DRIFT_PAUSE):
                text = await self._resume(name) + ". From now on it is measured anew"
            else:
                text = f"'{name}' goes on as before"
                if record is not None and record.state != "active":
                    text = f"Your answer is saved. '{name}' is still {record.state}: {record.reason}"
            self._drift.answer(prompt_id, answer, note)
            logger.info("Operator answered the drift check of '%s': %s", name, answer, extra=_DOMAIN)
            return text

    async def remove(self, name: str) -> str:
        """Stop running a strategy that holds nothing, so that it can be taken out of the portfolio."""
        async with self._one_at_a_time:
            self._check(name)
            if held := self._what_it_holds(name):
                msg = f"'{name}' still holds {held}. Close it first"
                raise CommandRefusedError(msg)
            if name in self._state.strategy_records():
                await self._pause(name, REMOVED_BY_OPERATOR)
            held, orders = self._what_it_holds(name), self._execution.working_orders(name)
            if held or orders:
                # Such as an entry that filled while it was being cancelled.
                what = f"holds {held}" if held else f"has an order in {orders[0].symbol} at IBKR"
                msg = f"'{name}' is paused, but it {what}. Close or cancel it first"
                raise CommandRefusedError(msg)
            for runner in self._runners:
                await runner.drop(name)
            logger.info("Operator removed '%s'", name, extra=_DOMAIN)
            return f"'{name}' no longer runs. It holds nothing and has no orders"

    async def stop(self) -> str:
        """End the process in the usual orderly way. Stops and targets stay at IBKR."""
        if self._execution.is_killed:
            msg = "The kill switch is closing all positions, and ends Atlas after that"
            raise CommandRefusedError(msg)
        if self._shutdown.shutdown_in_progress:
            return "Trading is stopping already"
        await self._shutdown.initiate("full", trigger="operator", reason="the operator stopped it")
        return "Trading stops. Stops and targets stay at IBKR"

    async def enter_price(self, trade_id: int, price: Decimal) -> str:
        """Set the price of a trade that IBKR did not report."""
        async with self._one_at_a_time:
            try:
                name, symbol, entry = enter_price(self._state.get_connection(), trade_id, price)
            except StateError as exc:
                raise CommandRefusedError(str(exc)) from exc
            self._execution.ledger.put_entry(name, symbol, entry)
            self._execution.ledger.mark_to_market(self._prices.get_last_price)
            logger.info("Operator entered %s as the price of trade %d", price, trade_id, extra=_DOMAIN)
            return f"Trade {trade_id} of {name} in {symbol} now counts with a price of {price}"

    # ── Parts of commands ────────────────────────────────────────────────

    def _check(self, name: str) -> None:
        if self._execution.is_killed:
            msg = "The kill switch has fired, so nothing can be changed"
            raise CommandRefusedError(msg)
        if self._shutdown.shutdown_in_progress:
            msg = "Atlas is stopping"
            raise CommandRefusedError(msg)
        if name not in {*self._releases.trading, *self._releases.refused, *self._state.strategy_records()}:
            msg = f"There is no strategy '{name}' in this account"
            raise UnknownStrategyError(msg)

        runner = self._runner_of(name)
        if runner is not None and not runner.ready:
            msg = "Atlas is still starting its strategies. Try again in a moment"
            raise CommandRefusedError(msg)

    def _runner_of(self, name: str) -> StrategyRunner | None:
        return next((runner for runner in self._runners if runner.serves(name)), None)

    async def _resume(self, name: str, *, cause_solved: bool = False) -> str:
        item = self._releases.trading.get(name)
        runner = self._runner_of(name)
        if item is None or runner is None:
            reason = self._releases.refused.get(name, "it is not in the portfolio of this account")
            msg = f"'{name}' cannot trade: {reason}"
            raise CommandRefusedError(msg)
        record = self._state.strategy_records().get(name)
        runs, state = runner.runs(name), record.state if record is not None else "not started"
        if state == "active" and runs:
            return f"'{name}' is active already"
        if not runs and not self._connection.status().connected:
            msg = f"'{name}' can only start while Atlas is connected to IBKR"
            raise CommandRefusedError(msg)
        if not runs and (state == "isolated" or (state == "disabled" and cause_solved)):
            self._make_anew(name)
        try:
            self._state.resume_strategy(name, cause_solved=cause_solved)
        except StateTransitionError as exc:
            raise CommandRefusedError(str(exc)) from exc
        if record is not None and record.reason == NO_STOP:
            await self._execution.restore_protection()  # pauses it again if a stop is still missing
            if self._state.get_state(name) != "active":
                msg = f"'{name}' stays paused: it holds a position without a stop-loss. Close it, or set one in TWS"
                raise CommandRefusedError(msg)
        logger.info("Operator resumed '%s', which was %s", name, state, extra=_DOMAIN)
        if not runs and not await self._start(runner, name):
            return (
                f"'{name}' may trade again, but could not be started now. The log says why. "
                "It is tried again at the next start of Atlas"
            )
        return self._resumed_text(name)

    async def _pause(self, name: str, reason: str) -> str:
        """Pause the strategy and cancel its entries. One that was stopped after errors stays so."""
        record = self._state.strategy_records().get(name)
        if record is None:
            msg = f"'{name}' did not start, so there is nothing to pause. The log says why"
            raise CommandRefusedError(msg)
        if record.state == "active":
            self._state.transition_state(name, "paused", reason=reason)
        elif record.goes_on_at_start:
            self._state.pause_at_start(name, reason)
        now = self._state.get_state(name)
        left = await self._execution.withdraw_entries(name)
        text = f"'{name}' is paused. It opens nothing. Its stop-loss, target and closing rule go on"
        if now != "paused":
            text = f"'{name}' is stopped after errors already. It opens nothing, and its closing rule does not run"
        if left:
            text += (
                f". IBKR did not confirm that its entry orders in {', '.join(left)} are cancelled, "
                "so they may still fill. Check them in TWS"
            )
        return text

    def _what_it_holds(self, name: str) -> str:
        positions = self._execution.ledger.get_positions_for_strategy(name).items()
        return ", ".join(
            f"{position.quantity.normalize():f} {symbol}" for symbol, position in positions if position.quantity
        )

    def _make_anew(self, name: str) -> None:
        """A strategy that failed may be left in any state, so it starts from its release."""
        try:
            self._releases.trading[name] = rebuilt(self._releases.trading[name])
        except Exception as exc:  # the code of a strategy can raise anything
            logger.exception("'%s' cannot be made from its release", name, extra=_DOMAIN)
            msg = f"'{name}' cannot start: {type(exc).__name__}: {exc}"
            raise CommandRefusedError(msg) from exc

    async def _start(self, runner: StrategyRunner, name: str) -> bool:
        try:
            return await asyncio.wait_for(runner.start(name), _START_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.critical("'%s' did not start in %.0f s", name, _START_TIMEOUT_SECONDS, extra=_DOMAIN)
        except Exception:
            logger.critical("'%s' did not start", name, exc_info=True, extra=_DOMAIN)
        return False

    def _resumed_text(self, name: str) -> str:
        text = f"'{name}' is active. It acts at its next run"
        if (blocked := self._releases.trading[name].no_entries) is not None:
            text += f". It still opens no positions: {blocked}"
        elif self._daily_breaker.is_halted:
            text += ". Nothing opens today, because the daily loss limit was reached"
        return text
