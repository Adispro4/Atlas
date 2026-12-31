"""Runs daily and weekly single-symbol strategies each morning, before the open.

Each one sees daily bars up to the last completed session, so it decides on
that session's close, and its orders go into the day's opening auction.
A symbol that it only reads may trade in another market. Then that market's
last completed session counts.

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

from src.core.alerts import alert
from src.core.bar_checks import describe, usable_bars
from src.core.const import EXTRA_BARS
from src.core.errors import IBKRError
from src.core.position_sizes import PositionSizes
from src.core.waiting import sleep_or_stop
from src.execution.orchestration import schedule as schedule_module
from src.execution.orchestration.dry_run_entries import settle_dry_run_entries
from src.execution.orchestration.instruments import OtherSymbol
from src.strategy.models import PositionView


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from datetime import date, datetime

    import pandas as pd

    from src.core.bar_checks import BarChecker
    from src.core.contracts import EquityContract
    from src.core.types import NotifierProtocol
    from src.execution.orchestration.bar_keeper import BarKeeper
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.dispatcher import _ActiveStrategy
    from src.execution.orchestration.drift_check import DriftCheck
    from src.execution.orchestration.instruments import Instrument, InstrumentFinder
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orchestration.turns import MorningTurns
    from src.execution.orders.execution import ExecutionManager
    from src.execution.orders.prices import PriceBook
    from src.execution.state.state import StatePersistence

    type Dispatch = Callable[
        [_ActiveStrategy, datetime, pd.DataFrame, float, PositionView | None, Mapping[str, pd.DataFrame]],
        Awaitable[None],
    ]


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
_TURN_SECONDS: float = 0.2
"""Between two looks at whether the strategies before are done."""


class DailyRunner:
    """Fetches the bars and calls each strategy once on every morning it is due, before the open of its market."""

    def __init__(  # noqa: PLR0913 - the parts of Atlas that a morning run needs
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
        calendars: Mapping[str, MorningSchedule] | None = None,
        turns: MorningTurns | None = None,
        sizes: PositionSizes | None = None,
        drift: DriftCheck | None = None,
        keeper: BarKeeper | None = None,
    ) -> None:
        self._schedules = schedules
        """By name of the market."""
        self._calendars = calendars or schedules
        """The same, also for markets of which strategies only read symbols."""
        self._requests = requests
        self._finder = finder
        self._prices = prices
        self._state = state_persistence
        self._execution = execution_manager
        self._ledger = execution_manager.ledger
        self._checker = checker
        self._notifier = notifier
        self._turns = turns
        self._sizes = sizes if sizes is not None else PositionSizes()
        self._drift = drift
        self._keeper = keeper

    async def find_instrument(
        self, strategy_name: str, *stop: asyncio.Event, reads: Sequence[str] = ()
    ) -> Instrument | None:
        """What a strategy trades and *reads*, or ``None`` with the reason logged."""
        return await self._finder.find(strategy_name, *stop, reads=reads)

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
                extra=_DOMAIN | alert("strategy_skipped"),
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
            await settle_dry_run_entries(self._execution, self._requests, schedule, day)
            today = [*due(day), *self._to_send_again(schedule, strategies, day)]
            if self._turns is not None:
                self._turns.only("single", strategies)
                for strategy in strategies.values():
                    instrument = strategy.instrument
                    if instrument is not None and instrument.market is schedule.market and strategy not in today:
                        self._turns.finished(strategy.name, day)
            await self._run_morning(schedule, day, today, dispatch, *stop)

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

    async def _run_morning(
        self,
        schedule: MorningSchedule,
        day: date,
        waiting: list[_ActiveStrategy],
        dispatch: Dispatch,
        *stop: asyncio.Event,
    ) -> None:
        """Run each strategy as soon as the bar of the last session is there and those before it have run."""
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
            held_back = False
            missing: dict[str, str] = {}
            for strategy in list(waiting):
                if any(event.is_set() for event in stop):
                    return
                if self._turns is not None and self._turns.waits_for(strategy.name, day, schedule):
                    held_back = True
                    continue
                bars = await self._bars_for(schedule, strategy, day, fetched)
                if isinstance(bars, str):
                    missing[strategy.name] = bars
                    continue
                waiting.remove(strategy)
                if schedule.is_past_deadline():
                    await self._give_up(day, [strategy, *waiting], "the deadline for orders has passed")
                    return
                await self._run_strategy(schedule, strategy, day, bars, dispatch)
                self._finished(strategy, day)
            if missing and not schedule.can_retry():
                for strategy in [strategy for strategy in waiting if strategy.name in missing]:
                    waiting.remove(strategy)
                    await self._give_up(day, [strategy], missing.pop(strategy.name))
            pause = _TURN_SECONDS if held_back and not missing else schedule_module.RETRY_SECONDS
            if waiting and not await sleep_or_stop(pause, *stop):
                return
        if self._keeper is not None:
            await self._keeper.keep(fetched, day)

    async def _bars_for(
        self, schedule: MorningSchedule, strategy: _ActiveStrategy, day: date, fetched: dict[str, pd.DataFrame]
    ) -> dict[str, pd.DataFrame] | str:
        """The bars of what the strategy trades and then of what it reads, or why they are not complete yet."""
        assert strategy.instrument is not None
        repeated = _repeated_run(schedule, strategy, day)
        found: dict[str, pd.DataFrame] = {}
        own = OtherSymbol(strategy.instrument.model, strategy.instrument.market)
        for item in (own, *strategy.instrument.others):
            calendar = schedule
            if item.market is not schedule.market:
                calendar = self._calendars[item.market.name]
                try:
                    await calendar.refresh()
                except (IBKRError, TimeoutError) as exc:
                    logger.warning("No calendar of %s yet: %s", item.market.city, exc or "no answer", extra=_DOMAIN)
                    return f"IBKR sent no trading calendar of {item.market.city}"
            wanted = strategy.min_warmup_bars + EXTRA_BARS
            if repeated is not None:
                wanted += len(calendar.sessions_since(repeated))
            bars = await self._completed_bars(item.model, calendar.last_session, wanted, day, fetched)
            if bars is None:
                of_symbol = "" if item is own else f" of {item.model.symbol}"
                return f"IBKR has no daily bar{of_symbol} for {calendar.last_session}"
            found[item.model.symbol] = bars
        return found

    async def _completed_bars(
        self, contract: EquityContract, last_session: date, wanted: int, day: date, fetched: dict[str, pd.DataFrame]
    ) -> pd.DataFrame | None:
        """Daily bars up to the last session as IBKR sent them, or ``None`` if a usable last one is not there yet."""
        import pandas as pd

        symbol = contract.symbol
        if symbol not in fetched or len(fetched[symbol]) < wanted:
            try:
                every_bar = await self._requests.daily_bars(contract.to_ibapi_contract(), wanted)
            except (IBKRError, TimeoutError) as exc:
                logger.warning("No daily bars of %s yet: %s", symbol, exc or "no answer", extra=_DOMAIN)
                return None
            completed = [bar for bar in every_bar if bar["timestamp"].date() < day]
            bars = pd.DataFrame(completed).set_index("timestamp") if completed else None
            usable = usable_bars(bars) if bars is not None else None
            newest = usable.index[-1].date() if usable is not None and len(usable) else None
            if bars is None or newest != last_session:
                logger.warning("The newest daily bar of %s is from %s", symbol, newest, extra=_DOMAIN)
                return None
            fetched[symbol] = bars
        return fetched[symbol]

    async def _run_strategy(
        self,
        schedule: MorningSchedule,
        strategy: _ActiveStrategy,
        day: date,
        bars: Mapping[str, pd.DataFrame],
        dispatch: Dispatch,
    ) -> None:
        """Check the *bars* of each symbol and call the strategy."""
        assert strategy.instrument is not None
        symbol, frequency = strategy.instrument.symbol, strategy.instrument.schedule
        usable = {name: usable_bars(of_symbol) for name, of_symbol in bars.items()}
        newest, newest_close = usable[symbol].index[-1].to_pydatetime(), float(usable[symbol]["close"].iloc[-1])
        repeated = _repeated_run(schedule, strategy, day)
        if repeated is not None:
            usable = {
                name: of_symbol[[stamp.date() < repeated for stamp in of_symbol.index]]
                for name, of_symbol in usable.items()
            }
        count = strategy.min_warmup_bars + EXTRA_BARS
        frames = {name: of_symbol.iloc[-count:] for name, of_symbol in usable.items()}
        frame = frames.pop(symbol)
        if len(frame) < strategy.min_warmup_bars:
            reason = f"it needs {strategy.min_warmup_bars} daily bars and IBKR has {len(frame)}"
            await self._give_up(day, [strategy], reason)
            return
        sessions = schedule.new_sessions(frequency, day) if repeated is None else schedule.sessions_since(repeated)
        findings = self._checker.findings(symbol, bars[symbol], sessions)
        for other in strategy.instrument.others:
            calendar = schedule if other.market is schedule.market else self._calendars[other.market.name]
            sessions = (
                schedule.new_sessions_of_other(frequency, day, calendar)
                if repeated is None
                else calendar.sessions_since(repeated)
            )
            findings += self._checker.findings(other.model.symbol, bars[other.model.symbol], sessions)
        if findings:
            await self._give_up(day, [strategy], describe(findings))
            return
        try:
            position = await self._position(schedule, strategy.name, symbol)
        except (IBKRError, TimeoutError) as exc:
            reason = f"IBKR did not say how many sessions its position is old: {exc or 'no answer'}"
            await self._give_up(day, [strategy], reason)
            return
        if self._drift is not None:
            await self._drift.catch_up(strategy.name)
        when, close = frame.index[-1].to_pydatetime(), float(frame["close"].iloc[-1])
        self._prices.update_close(symbol, newest_close, newest)
        strategy.bars_delivered = max(strategy.bars_delivered, len(frame))
        await dispatch(strategy, when, frame, close, position, frames)
        self._state.record_run(strategy.name, day)

    async def _position(self, schedule: MorningSchedule, strategy_name: str, symbol: str) -> PositionView | None:
        """What the strategy is told about its position. The ledger survives a restart, so this does too."""
        held = self._ledger.get_position(strategy_name, symbol)
        if not held.quantity:
            return None
        quantity = self._sizes.as_wanted(strategy_name, symbol, held.quantity)
        return PositionView(
            side="long" if held.quantity > 0 else "short",
            quantity=float(abs(quantity)),
            avg_entry_price=float(held.avg_entry_price),
            sessions_held=await schedule.sessions_held(held.entry_time.astimezone(schedule.market.zone).date()),
        )

    def _finished(self, strategy: _ActiveStrategy, day: date) -> None:
        if self._turns is not None:
            self._turns.finished(strategy.name, day)

    async def _give_up(self, day: date, strategies: list[_ActiveStrategy], reason: str) -> None:
        """Log, record and report that these strategies skip the day. Their positions stay as they are."""
        for strategy in strategies:
            self._finished(strategy, day)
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
