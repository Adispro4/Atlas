"""Runs daily and weekly single-symbol strategies each morning, before the open.

Each one sees daily bars up to the last completed session, so it decides on
that session's close, and its orders go into the day's opening auction.

An entry of a weekly strategy that waits for a level is a day order. Until it
fills, it is sent again on each morning up to the next weekly run, by asking
the strategy again on the same bars.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import time
from typing import TYPE_CHECKING

from src.core.bar_checks import describe, usable_bars
from src.core.const import EXTRA_BARS
from src.core.errors import IBKRError
from src.core.precision import to_execution_decimal
from src.core.waiting import sleep_or_stop
from src.execution.orchestration import schedule as schedule_module
from src.strategy.models import PositionView


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from datetime import date, datetime

    import pandas as pd

    from src.core.bar_checks import BarChecker
    from src.core.types import NotifierProtocol
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.dispatcher import _ActiveStrategy
    from src.execution.orchestration.instruments import Instrument, InstrumentFinder
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orders.execution import ExecutionManager
    from src.execution.orders.prices import PriceBook
    from src.execution.state.state import StatePersistence

    type Dispatch = Callable[[_ActiveStrategy, datetime, pd.DataFrame, float, PositionView | None], Awaitable[None]]


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}


class DailyRunner:
    """Fetches the bars and calls each strategy once on every morning it is due, before the open of its market."""

    def __init__(
        self,
        *,
        schedules: Mapping[str, MorningSchedule],
        requests: BrokerRequests,
        finder: InstrumentFinder,
        prices: PriceBook,
        state_persistence: StatePersistence,
        execution_manager: ExecutionManager,
        checker: BarChecker,
        notifier: NotifierProtocol | None = None,
    ) -> None:
        self._schedules = schedules
        """By name of the market."""
        self._requests = requests
        self._finder = finder
        self._prices = prices
        self._state = state_persistence
        self._execution = execution_manager
        self._ledger = execution_manager.ledger
        self._checker = checker
        self._notifier = notifier

    async def find_instrument(self, strategy_name: str, *stop: asyncio.Event) -> Instrument | None:
        """What a strategy trades, or ``None`` with the reason logged."""
        return await self._finder.find(strategy_name, *stop)

    async def run(self, strategies: Mapping[str, _ActiveStrategy], dispatch: Dispatch, *stop: asyncio.Event) -> None:
        """Run the strategies that are due every trading morning, until a *stop* event is set."""
        async with asyncio.TaskGroup() as markets:
            for schedule in self._schedules.values():
                markets.create_task(self._run_alone(schedule, strategies, dispatch, *stop))

    async def _run_alone(
        self,
        schedule: MorningSchedule,
        strategies: Mapping[str, _ActiveStrategy],
        dispatch: Dispatch,
        *stop: asyncio.Event,
    ) -> None:
        """Run one market. A fault there must not stop the others."""
        try:
            await self._run_market(schedule, strategies, dispatch, *stop)
        except Exception:
            logger.critical(
                "Strategies in %s no longer run until the next start. Their stops and targets stay at IBKR.",
                schedule.market.city,
                exc_info=True,
                extra=_DOMAIN,
            )

    async def _run_market(
        self,
        schedule: MorningSchedule,
        strategies: Mapping[str, _ActiveStrategy],
        dispatch: Dispatch,
        *stop: asyncio.Event,
    ) -> None:
        def due(day: date) -> list[_ActiveStrategy]:
            return [
                strategy
                for strategy in strategies.values()
                if strategy.instrument is not None
                and strategy.instrument.market is schedule.market
                and schedule.is_due(strategy.instrument.schedule, day)
            ]

        def already_ran(day: date) -> bool:
            return all(self._state.last_run(strategy.name) == day for strategy in due(day))

        day: date | None = None
        while (day := await schedule.next_run(day, already_ran, *stop)) is not None:
            await self._settle_dry_run_entries(schedule, day)
            again = self._to_send_again(schedule, strategies, day)
            await self._run_morning(schedule, day, [*due(day), *again], dispatch, *stop)

    def _to_send_again(
        self, schedule: MorningSchedule, strategies: Mapping[str, _ActiveStrategy], day: date
    ) -> list[_ActiveStrategy]:
        """Weekly strategies that are not due on *day* and whose entry still waits for its level."""
        weekly_run = schedule.last_weekly_run(day)
        if weekly_run is None or schedule.is_due("weekly", day):
            return []
        since = schedule.market.at(weekly_run, time())
        return [
            strategy
            for strategy in strategies.values()
            if strategy.instrument is not None
            and strategy.instrument.market is schedule.market
            and strategy.instrument.schedule == "weekly"
            and not self._ledger.get_position(strategy.name, strategy.instrument.symbol).quantity
            and self._execution.is_unfilled_stop_entry(strategy.name, strategy.instrument.symbol, since)
        ]

    async def _settle_dry_run_entries(self, schedule: MorningSchedule, day: date) -> None:
        """Decide by the bars of past days which stop entries of a dry run filled."""
        import pandas as pd

        for order, made_at in self._execution.waiting_dry_run_entries():
            contract = self._execution.contract(order.symbol)
            made_on = made_at.astimezone(schedule.market.zone).date()
            if self._execution.market_of(order.symbol) is not schedule.market or made_on >= day:
                continue
            try:
                sessions = len(schedule.sessions_since(made_on))
                bars = await self._requests.daily_bars(contract.to_ibapi_contract(), sessions + EXTRA_BARS)
            except (IBKRError, TimeoutError) as exc:
                logger.warning("No daily bars of %s to settle its entry: %s", order.symbol, exc, extra=_DOMAIN)
                continue
            of_day = usable_bars(pd.DataFrame([bar for bar in bars if bar["timestamp"].date() == made_on]))
            if of_day.empty and made_on in schedule.sessions_since(made_on):
                logger.warning("IBKR has no usable bar of %s for %s yet", order.symbol, made_on, extra=_DOMAIN)
                continue
            prices = None
            if not of_day.empty:
                opens, high, low = (
                    to_execution_decimal(float(of_day[name].iloc[0])) for name in ("open", "high", "low")
                )
                prices = opens, high, low
            self._execution.settle_dry_run_entry(order, made_at, prices)

    async def _run_morning(
        self,
        schedule: MorningSchedule,
        day: date,
        waiting: list[_ActiveStrategy],
        dispatch: Dispatch,
        *stop: asyncio.Event,
    ) -> None:
        """Run each strategy as soon as the bar of the last session is there."""
        fetched: dict[str, pd.DataFrame] = {}
        logger.info(
            "Morning run of %s in %s on the close of %s: %s",
            day,
            schedule.market.city,
            schedule.last_session,
            [strategy.name for strategy in waiting],
            extra=_DOMAIN,
        )
        while waiting:
            for strategy in list(waiting):
                if any(event.is_set() for event in stop):
                    return
                bars = await self._completed_bars(schedule, strategy, day, fetched)
                if bars is None:
                    continue
                waiting.remove(strategy)
                if schedule.is_past_deadline():
                    await self._give_up(day, [strategy, *waiting], "the deadline for orders has passed")
                    return
                await self._run_strategy(schedule, strategy, day, bars, dispatch)
            if waiting and not schedule.can_retry():
                await self._give_up(day, waiting, f"IBKR has no daily bar for {schedule.last_session}")
                return
            if waiting and not await sleep_or_stop(schedule_module.RETRY_SECONDS, *stop):
                return

    async def _completed_bars(
        self, schedule: MorningSchedule, strategy: _ActiveStrategy, day: date, fetched: dict[str, pd.DataFrame]
    ) -> pd.DataFrame | None:
        """Daily bars up to the last session as IBKR sent them, or ``None`` if a usable last one is not there yet."""
        import pandas as pd

        assert strategy.instrument is not None
        symbol = strategy.instrument.symbol
        wanted = strategy.min_warmup_bars + EXTRA_BARS
        if repeated := _repeated_run(schedule, strategy, day):
            wanted += len(schedule.sessions_since(repeated))
        if symbol not in fetched or len(fetched[symbol]) < wanted:
            try:
                every_bar = await self._requests.daily_bars(strategy.instrument.model.to_ibapi_contract(), wanted)
            except (IBKRError, TimeoutError) as exc:
                logger.warning("No daily bars of %s yet: %s", symbol, exc or "no answer", extra=_DOMAIN)
                return None
            completed = [bar for bar in every_bar if bar["timestamp"].date() < day]
            bars = pd.DataFrame(completed).set_index("timestamp") if completed else None
            usable = usable_bars(bars) if bars is not None else None
            newest = usable.index[-1].date() if usable is not None and len(usable) else None
            if bars is None or newest != schedule.last_session:
                logger.warning("The newest daily bar of %s is from %s", symbol, newest, extra=_DOMAIN)
                return None
            fetched[symbol] = bars
        return fetched[symbol]

    async def _run_strategy(
        self, schedule: MorningSchedule, strategy: _ActiveStrategy, day: date, bars: pd.DataFrame, dispatch: Dispatch
    ) -> None:
        assert strategy.instrument is not None
        symbol = strategy.instrument.symbol
        usable = usable_bars(bars)
        newest, newest_close = usable.index[-1].to_pydatetime(), float(usable["close"].iloc[-1])
        repeated = _repeated_run(schedule, strategy, day)
        if repeated is not None:
            usable = usable[[stamp.date() < repeated for stamp in usable.index]]
        frame = usable.iloc[-(strategy.min_warmup_bars + EXTRA_BARS) :]
        if len(frame) < strategy.min_warmup_bars:
            reason = f"it needs {strategy.min_warmup_bars} daily bars and IBKR has {len(frame)}"
            await self._give_up(day, [strategy], reason)
            return
        sessions = (
            schedule.new_sessions(strategy.instrument.schedule, day)
            if repeated is None
            else schedule.sessions_since(repeated)
        )
        if findings := self._checker.findings(symbol, bars, sessions):
            await self._give_up(day, [strategy], describe(findings))
            return
        try:
            position = await self._position(schedule, strategy.name, symbol)
        except (IBKRError, TimeoutError) as exc:
            reason = f"IBKR did not say how many sessions its position is old: {exc or 'no answer'}"
            await self._give_up(day, [strategy], reason)
            return
        when, close = frame.index[-1].to_pydatetime(), float(frame["close"].iloc[-1])
        self._prices.update_close(symbol, newest_close, newest)
        strategy.bars_delivered = max(strategy.bars_delivered, len(frame))
        await dispatch(strategy, when, frame, close, position)
        self._state.record_run(strategy.name, day)

    async def _position(self, schedule: MorningSchedule, strategy_name: str, symbol: str) -> PositionView | None:
        """What the strategy is told about its position. The ledger survives a restart, so this does too."""
        held = self._ledger.get_position(strategy_name, symbol)
        if not held.quantity:
            return None
        return PositionView(
            side="long" if held.quantity > 0 else "short",
            quantity=float(abs(held.quantity)),
            avg_entry_price=float(held.avg_entry_price),
            sessions_held=await schedule.sessions_held(held.entry_time.astimezone(schedule.market.zone).date()),
        )

    async def _give_up(self, day: date, strategies: list[_ActiveStrategy], reason: str) -> None:
        """Log, record and report that these strategies skip the day. Their positions stay as they are."""
        for strategy in strategies:
            message = f"Strategy '{strategy.name}' sends no order for the open of {day}: {reason}"
            logger.critical(message, extra=_DOMAIN)
            symbol = strategy.instrument.symbol if strategy.instrument is not None else None
            self._state.history.record_signal(strategy.name, "missed", reason=reason, symbol=symbol)
            if self._notifier is not None:
                with contextlib.suppress(OSError, RuntimeError, TypeError, AttributeError):
                    await self._notifier.send_alert("CRITICAL", "strategy_skipped", message, strategy.name)


def _repeated_run(schedule: MorningSchedule, strategy: _ActiveStrategy, day: date) -> date | None:
    """The day of the weekly run whose entry is sent again on *day*, or ``None`` if the strategy is due itself."""
    if strategy.instrument is None or schedule.is_due(strategy.instrument.schedule, day):
        return None
    return schedule.last_weekly_run(day)
