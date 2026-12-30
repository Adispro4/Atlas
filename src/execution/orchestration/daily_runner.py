"""Runs daily and weekly single-symbol strategies each morning, before the open.

Each one sees daily bars up to the last completed session, so it decides on
that session's close, and its orders go into the day's opening auction.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from src.core.errors import IBKRError
from src.core.waiting import sleep_or_stop
from src.execution.orchestration import schedule as schedule_module
from src.execution.orchestration.instruments import Instrument, InstrumentError, resolve


if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable, Mapping
    from datetime import date, datetime

    import pandas as pd

    from src.core.config import InstrumentConfig
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.dispatcher import _ActiveStrategy
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orders.prices import PriceBook
    from src.execution.orders.trading_hours import TradingHours
    from src.execution.state.state import StatePersistence

    type Dispatch = Callable[[_ActiveStrategy, datetime, pd.DataFrame, float], Awaitable[None]]


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

_EXTRA_BARS = 50
"""Bars given to a strategy beyond its warm-up."""

_RESOLVE_ATTEMPTS = 3
_RESOLVE_RETRY_SECONDS: float = 5.0


class DailyRunner:
    """Fetches the bars and calls each strategy once on every morning it is due."""

    def __init__(
        self,
        *,
        schedule: MorningSchedule,
        requests: BrokerRequests,
        hours: TradingHours,
        prices: PriceBook,
        state_persistence: StatePersistence,
        instruments: Mapping[str, InstrumentConfig],
    ) -> None:
        self._schedule = schedule
        self._requests = requests
        self._hours = hours
        self._prices = prices
        self._state = state_persistence
        self._instruments = instruments

    async def find_instrument(self, strategy_name: str, *stop: asyncio.Event) -> Instrument | None:
        """What a strategy trades, or ``None`` with the reason logged."""
        config = self._instruments.get(strategy_name)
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
                return await resolve(config, self._requests, self._hours)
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
        fetched: dict[str, list[dict[str, Any]]] = {}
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
                    self._give_up(day, [strategy, *waiting], "the deadline for orders has passed")
                    return
                await self._run_strategy(strategy, day, bars, dispatch)
            if waiting and not self._schedule.can_retry():
                self._give_up(day, waiting, f"IBKR has no daily bar for {self._schedule.last_session}")
                return
            if waiting and not await sleep_or_stop(schedule_module.RETRY_SECONDS, *stop):
                return

    async def _completed_bars(
        self, strategy: _ActiveStrategy, day: date, fetched: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]] | None:
        """Daily bars up to the last session, or ``None`` if IBKR does not have them yet."""
        assert strategy.instrument is not None
        symbol = strategy.instrument.symbol
        wanted = strategy.min_warmup_bars + _EXTRA_BARS
        bars = fetched.get(symbol, [])
        if len(bars) < wanted:
            try:
                every_bar = await self._requests.daily_bars(strategy.instrument.model.to_ibapi_contract(), wanted)
            except (IBKRError, TimeoutError) as exc:
                logger.warning("No daily bars of %s yet: %s", symbol, exc or "no answer", extra=_DOMAIN)
                return None
            bars = [bar for bar in every_bar if bar["timestamp"].date() < day and _is_valid(bar)]
            if not bars or bars[-1]["timestamp"].date() != self._schedule.last_session:
                newest = bars[-1]["timestamp"].date() if bars else None
                logger.warning("The newest daily bar of %s is from %s", symbol, newest, extra=_DOMAIN)
                return None
            fetched[symbol] = bars
        return bars

    async def _run_strategy(
        self, strategy: _ActiveStrategy, day: date, bars: list[dict[str, Any]], dispatch: Dispatch
    ) -> None:
        import pandas as pd

        if len(bars) < strategy.min_warmup_bars:
            logger.error(
                "Strategy '%s' does not run: it needs %d daily bars and IBKR has %d",
                strategy.name,
                strategy.min_warmup_bars,
                len(bars),
                extra=_DOMAIN,
            )
            self._record_missed(strategy, f"it needs {strategy.min_warmup_bars} daily bars and IBKR has {len(bars)}")
            return
        assert strategy.instrument is not None
        newest = bars[-1]
        self._prices.update(strategy.instrument.symbol, newest["close"], newest["timestamp"])
        frame = pd.DataFrame(bars[-(strategy.min_warmup_bars + _EXTRA_BARS) :]).set_index("timestamp")
        strategy.bars_delivered = max(strategy.bars_delivered, len(frame))
        await dispatch(strategy, newest["timestamp"], frame, newest["close"])
        self._state.record_run(strategy.name, day)

    def _give_up(self, day: date, strategies: list[_ActiveStrategy], reason: str) -> None:
        for strategy in strategies:
            logger.critical(
                "Strategy '%s' sends no order for the open of %s: %s", strategy.name, day, reason, extra=_DOMAIN
            )
            self._record_missed(strategy, reason)

    def _record_missed(self, strategy: _ActiveStrategy, reason: str) -> None:
        symbol = strategy.instrument.symbol if strategy.instrument is not None else None
        self._state.history.record_signal(strategy.name, "missed", reason=reason, symbol=symbol)


def _is_valid(bar: dict[str, Any]) -> bool:
    from src.execution.orchestration.dispatcher import _validate_bar

    return _validate_bar(bar) and bar["close"] > 0
