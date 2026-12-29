"""When daily, weekly and monthly strategies run: before the open, on the last completed session.

IBKR provides the calendar. The hours of SPY say whether the market opens
today, and its past sessions say which daily bar must be the newest.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from src.core.contracts import EquityContract
from src.core.errors import IBKRError
from src.core.waiting import sleep_or_stop, sleep_until
from src.execution.orders.trading_hours import MARKET_SYMBOL


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.core.config import ExecutionConfig
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orders.trading_hours import TradingHours


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

ET = ZoneInfo("America/New_York")

RETRY_SECONDS: float = 30.0
LAST_RETRY_BEFORE_DEADLINE = timedelta(minutes=5)
"""Data that is still missing this long before the deadline is given up."""

_CALENDAR_DAYS = 40
"""How far back past sessions are read: enough to find the first session of a month."""

_SATURDAY = 5


class MorningSchedule:
    """The market calendar, and the times of each morning's run."""

    def __init__(self, requests: BrokerRequests, hours: TradingHours, config: ExecutionConfig) -> None:
        self._requests = requests
        self._hours = hours
        self._wake = _parse_time(config.daily_wake_time_et)
        self._deadline = _parse_time(config.order_submission_deadline_et)
        self._weekly_day = config.weekly_rebalance_day
        self._past_sessions: set[date] = set()
        self._sessions_read_on: date | None = None
        self._refreshing = asyncio.Lock()

    # ── Calendar ─────────────────────────────────────────────────────────

    async def refresh(self) -> None:
        """Read the market's hours and past sessions, once a day.

        Raises ``IBKRError`` or ``TimeoutError`` if IBKR does not provide them.
        """
        async with self._refreshing:
            today = _today()
            if self._sessions_read_on == today and self._hours.knows(MARKET_SYMBOL, today):
                return
            contract: Any = EquityContract(symbol=MARKET_SYMBOL, primary_exchange="ARCA").to_ibapi_contract()
            details = await self._requests.contract_details(contract)
            if details:
                self._hours.update(MARKET_SYMBOL, details[0]["liquidHours"], details[0]["timeZoneId"])
            if not self._hours.knows(MARKET_SYMBOL, today):
                raise IBKRError(0, "transient", f"IBKR sent no trading hours of {MARKET_SYMBOL} for {today}")
            sessions = await self._requests.past_sessions(contract, today - timedelta(days=_CALENDAR_DAYS))
            self._past_sessions = {day for day in sessions if day < today}
            if not self._past_sessions:
                raise IBKRError(0, "transient", f"IBKR sent no past sessions of {MARKET_SYMBOL}")
            self._sessions_read_on = today

    def is_trading_day(self, day: date) -> bool:
        """Whether the market opens on *day*. Needs ``refresh()`` on or shortly before it."""
        return self._hours.session(MARKET_SYMBOL, day) is not None

    @property
    def last_session(self) -> date:
        """The last completed session, whose daily bar strategies run on."""
        return max(self._past_sessions)

    def is_due(self, frequency: str, day: date) -> bool:
        """Whether strategies with this frequency run on *day*, which is a trading day.

        Weekly means the first session on or after ``weekly_rebalance_day``
        of that week. Monthly means the first session of the month.
        """
        if frequency == "daily":
            return True
        weekly_first = day - timedelta(days=day.weekday() - self._weekly_day)
        first = weekly_first if frequency == "weekly" else day.replace(day=1)
        return first <= day and not any(first <= session < day for session in self._past_sessions)

    # ── Times ────────────────────────────────────────────────────────────

    def deadline(self, day: date) -> datetime:
        """After this, no order for the open of *day* is sent."""
        return datetime.combine(day, self._deadline, ET).astimezone(UTC)

    def is_past_deadline(self) -> bool:
        """Whether it is too late for today's open."""
        return datetime.now(UTC) >= self.deadline(_today())

    def can_retry(self) -> bool:
        """Whether there is still time to wait for missing data."""
        return datetime.now(UTC) < self.deadline(_today()) - LAST_RETRY_BEFORE_DEADLINE

    async def next_run(
        self, after: date | None, already_ran: Callable[[date], bool], *stop: asyncio.Event
    ) -> date | None:
        """Wait for the next morning run after the one of *after*, and return its day.

        A run whose deadline has passed is reported and skipped, never made
        up later in the day. Returns ``None`` once a *stop* event is set.
        """
        day = _today() if after is None else after + timedelta(days=1)
        while True:
            day = max(day, _today())
            if day.weekday() >= _SATURDAY:
                day += timedelta(days=1)
                continue
            if not await sleep_until(datetime.combine(day, self._wake, ET).astimezone(UTC), *stop):
                return None
            if day == _today() and await self._refreshed(*stop) and self.is_trading_day(day):
                if not self.is_past_deadline():
                    return day
                if not already_ran(day):
                    self._report_missed(day)
            if any(event.is_set() for event in stop):
                return None
            day += timedelta(days=1)

    async def _refreshed(self, *stop: asyncio.Event) -> bool:
        while True:
            try:
                await self.refresh()
                return True
            except (IBKRError, TimeoutError) as exc:
                if not self.can_retry():
                    logger.critical("No trading calendar from IBKR, so no strategy runs today: %s", exc, extra=_DOMAIN)
                    return False
                logger.warning("No trading calendar from IBKR yet: %s", exc, extra=_DOMAIN)
            if not await sleep_or_stop(RETRY_SECONDS, *stop):
                return False

    def _report_missed(self, day: date) -> None:
        session = self._hours.session(MARKET_SYMBOL, day)
        closed = session is not None and datetime.now(UTC) >= session[1]
        logger.log(
            logging.WARNING if closed else logging.CRITICAL,
            "The strategy run of %s was missed: it is past %s in New York. It is not made up.",
            day,
            self._deadline.strftime("%H:%M"),
            extra=_DOMAIN,
        )


def _today() -> date:
    return datetime.now(ET).date()


def _parse_time(text: str) -> time:
    return time(int(text[:2]), int(text[3:5]))
