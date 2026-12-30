"""Runs daily and weekly single-symbol strategies each morning, before the open.

Each one sees daily bars up to the last completed session, so it decides on
that session's close, and its orders go into the day's opening auction.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

from src.core.bar_checks import describe, usable_bars
from src.core.const import EXTRA_BARS
from src.core.errors import IBKRError
from src.core.waiting import sleep_or_stop
from src.execution.orchestration import schedule as schedule_module
from src.execution.orchestration.instruments import Instrument, InstrumentError, resolve
from src.strategy.models import PositionView


if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable, Mapping
    from datetime import date, datetime

    import pandas as pd

    from src.core.bar_checks import BarChecker
    from src.core.config import ExecutionConfig
    from src.core.types import NotifierProtocol
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.dispatcher import _ActiveStrategy
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orders.execution import VirtualLedger
    from src.execution.orders.prices import PriceBook
    from src.execution.orders.trading_hours import TradingHours
    from src.execution.state.state import StatePersistence

    type Dispatch = Callable[[_ActiveStrategy, datetime, pd.DataFrame, float, PositionView | None], Awaitable[None]]


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

_RESOLVE_ATTEMPTS = 3
_RESOLVE_RETRY_SECONDS: float = 5.0


class DailyRunner:
    """Fetches the bars and calls each strategy once on every morning it is due."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        schedule: MorningSchedule,
        requests: BrokerRequests,
        hours: TradingHours,
        prices: PriceBook,
        state_persistence: StatePersistence,
        ledger: VirtualLedger,
        execution: ExecutionConfig,
        checker: BarChecker,
        notifier: NotifierProtocol | None = None,
    ) -> None:
        self._schedule = schedule
        self._requests = requests
        self._hours = hours
        self._prices = prices
        self._state = state_persistence
        self._ledger = ledger
        self._execution = execution
        self._checker = checker
        self._notifier = notifier

    async def find_instrument(self, strategy_name: str, *stop: asyncio.Event) -> Instrument | None:
        """What a strategy trades, or ``None`` with the reason logged."""
        config = self._execution.instruments.get(strategy_name)
        if config is None:
            logger.error(
                "Strategy '%s' is not activated: execution.instruments has no entry for it",
                strategy_name,
                extra=_DOMAIN,
            )
            return None
        problem: Exception | None = None
        for attempt in range(_RESOLVE_ATTEMPTS):
            if attempt and not await sleep_or_stop(_RESOLVE_RETRY_SECONDS, *stop):
                return None
            try:
                return await resolve(self._execution, strategy_name, self._requests, self._hours)
            except (InstrumentError, IBKRError) as exc:
                problem = exc
                if isinstance(exc, InstrumentError) or exc.severity == "fatal":
                    break
            except TimeoutError:
                problem = TimeoutError(f"IBKR did not answer about {config.symbol}")
        logger.critical("Strategy '%s' is not activated: %s", strategy_name, problem, extra=_DOMAIN)
        return None

    async def run(self, strategies: Mapping[str, _ActiveStrategy], dispatch: Dispatch, *stop: asyncio.Event) -> None:
        """Run the strategies that are due every trading morning, until a *stop* event is set."""

        def due(day: date) -> list[_ActiveStrategy]:
            return [
                strategy
                for strategy in strategies.values()
                if strategy.instrument is not None and self._schedule.is_due(strategy.instrument.schedule, day)
            ]

        def already_ran(day: date) -> bool:
            return all(self._state.last_run(strategy.name) == day for strategy in due(day))

        day: date | None = None
        while (day := await self._schedule.next_run(day, already_ran, *stop)) is not None:
            await self._run_morning(day, due(day), dispatch, *stop)

    async def _run_morning(
        self, day: date, waiting: list[_ActiveStrategy], dispatch: Dispatch, *stop: asyncio.Event
    ) -> None:
        """Run each strategy as soon as the bar of the last session is there."""
        fetched: dict[str, pd.DataFrame] = {}
        logger.info(
            "Morning run of %s on the close of %s: %s",
            day,
            self._schedule.last_session,
            [strategy.name for strategy in waiting],
            extra=_DOMAIN,
        )
        while waiting:
            for strategy in list(waiting):
                if any(event.is_set() for event in stop):
                    return
                bars = await self._completed_bars(strategy, day, fetched)
                if bars is None:
                    continue
                waiting.remove(strategy)
                if self._schedule.is_past_deadline():
                    await self._give_up(day, [strategy, *waiting], "the deadline for orders has passed")
                    return
                await self._run_strategy(strategy, day, bars, dispatch)
            if waiting and not self._schedule.can_retry():
                await self._give_up(day, waiting, f"IBKR has no daily bar for {self._schedule.last_session}")
                return
            if waiting and not await sleep_or_stop(schedule_module.RETRY_SECONDS, *stop):
                return

    async def _completed_bars(
        self, strategy: _ActiveStrategy, day: date, fetched: dict[str, pd.DataFrame]
    ) -> pd.DataFrame | None:
        """Daily bars up to the last session as IBKR sent them, or ``None`` if a usable last one is not there yet."""
        import pandas as pd

        assert strategy.instrument is not None
        symbol = strategy.instrument.symbol
        wanted = strategy.min_warmup_bars + EXTRA_BARS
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
            if bars is None or newest != self._schedule.last_session:
                logger.warning("The newest daily bar of %s is from %s", symbol, newest, extra=_DOMAIN)
                return None
            fetched[symbol] = bars
        return fetched[symbol]

    async def _run_strategy(self, strategy: _ActiveStrategy, day: date, bars: pd.DataFrame, dispatch: Dispatch) -> None:
        assert strategy.instrument is not None
        symbol = strategy.instrument.symbol
        frame = usable_bars(bars).iloc[-(strategy.min_warmup_bars + EXTRA_BARS) :]
        if len(frame) < strategy.min_warmup_bars:
            reason = f"it needs {strategy.min_warmup_bars} daily bars and IBKR has {len(frame)}"
            await self._give_up(day, [strategy], reason)
            return
        sessions = self._schedule.new_sessions(strategy.instrument.schedule, day)
        if findings := self._checker.findings(symbol, bars, sessions):
            await self._give_up(day, [strategy], describe(findings))
            return
        try:
            position = await self._position(strategy.name, symbol)
        except (IBKRError, TimeoutError) as exc:
            reason = f"IBKR did not say how many sessions its position is old: {exc or 'no answer'}"
            await self._give_up(day, [strategy], reason)
            return
        when, close = frame.index[-1].to_pydatetime(), float(frame["close"].iloc[-1])
        self._prices.update_close(symbol, close, when)
        strategy.bars_delivered = max(strategy.bars_delivered, len(frame))
        await dispatch(strategy, when, frame, close, position)
        self._state.record_run(strategy.name, day)

    async def _position(self, strategy_name: str, symbol: str) -> PositionView | None:
        """What the strategy is told about its position. The ledger survives a restart, so this does too."""
        held = self._ledger.get_position(strategy_name, symbol)
        if not held.quantity:
            return None
        return PositionView(
            side="long" if held.quantity > 0 else "short",
            quantity=float(abs(held.quantity)),
            avg_entry_price=float(held.avg_entry_price),
            sessions_held=await self._schedule.sessions_held(held.entry_time.astimezone(schedule_module.ET).date()),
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
