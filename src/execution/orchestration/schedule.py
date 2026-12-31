"""When daily, weekly and monthly strategies run: before the open, on the last completed session.

IBKR provides the calendar. The hours of one large fund say whether its market
opens today, and its past sessions say which daily bar must be the newest.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from src.core.alerts import alert
from src.core.errors import IBKRError
from src.core.markets import US
from src.core.order_rules import is_due, last_weekly_run, new_sessions, new_sessions_of_other, sessions_held
from src.core.waiting import sleep_or_stop, sleep_until


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.core.config import ExecutionConfig
    from src.core.markets import Market
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orders.rates import LiveRates
    from src.execution.orders.trading_hours import TradingHours


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

RETRY_SECONDS: float = 30.0
LAST_RETRY_BEFORE_DEADLINE = timedelta(minutes=5)
"""Data that is still missing this long before the deadline is given up."""

_CALENDAR_DAYS = 40
"""How far back past sessions are read: enough to find the first session of a month."""

_SATURDAY = 5


class MorningSchedule:
    """The calendar of one market, and the times of each morning's run."""

    def __init__(
        self,
        requests: BrokerRequests,
        hours: TradingHours,
        config: ExecutionConfig,
        rates: LiveRates | None = None,
        market: Market = US,
    ) -> None:
        self.market = market
        self._rates = rates
        self._requests = requests
        self._hours = hours
        times = config.markets.of(market)
        self._wake, self._deadline = time.fromisoformat(times.run), time.fromisoformat(times.deadline)
        self._weekly_day = config.weekly_rebalance_day
        self._past_sessions: set[date] = set()
        self._sessions_read_on: date | None = None
        self._known_sessions: set[date] = set()
        self._known_since: date | None = None
        """First day from which ``_known_sessions`` has every session until now."""
        self._refreshing = asyncio.Lock()

    # ── Calendar ─────────────────────────────────────────────────────────

    async def refresh(self) -> None:
        """Read the market's hours and past sessions, once a day.

        Raises ``IBKRError`` or ``TimeoutError`` if IBKR does not provide them.
        """
        async with self._refreshing:
            today, calendar = self.market.today(), self.market.calendar
            if self._sessions_read_on == today and self._hours.knows_market(self.market, today):
                return
            contract = calendar.to_ibapi_contract()
            details = await self._requests.contract_details(contract)
            if details:
                self._hours.update_market(self.market, details[0]["liquidHours"], details[0]["timeZoneId"])
            if not self._hours.knows_market(self.market, today):
                raise IBKRError(0, "transient", f"IBKR sent no trading hours of {calendar.symbol} for {today}")
            since = today - timedelta(days=_CALENDAR_DAYS)
            sessions = await self._requests.past_sessions(contract, since)
            self._past_sessions = {day for day in sessions if day < today}
            if not self._past_sessions:
                raise IBKRError(0, "transient", f"IBKR sent no past sessions of {calendar.symbol}")
            if self._known_since is None or self._sessions_read_on is None or self._sessions_read_on < since:
                self._known_sessions, self._known_since = set(), since
            self._known_sessions |= self._past_sessions
            self._sessions_read_on = today

    def is_trading_day(self, day: date) -> bool:
        """Whether the market opens on *day*. Needs ``refresh()`` on or shortly before it."""
        return self._hours.market_session(self.market, day) is not None

    def close(self, day: date) -> datetime | None:
        """When the regular session of *day* ends, in UTC. ``None`` if closed or unknown."""
        session = self._hours.market_session(self.market, day)
        return session[1] if session is not None else None

    @property
    def last_session(self) -> date:
        """The last completed session, whose daily bar strategies run on."""
        return max(self._past_sessions)

    @property
    def past_sessions(self) -> frozenset[date]:
        """The sessions of the last weeks before the day of the last ``refresh()``."""
        return frozenset(self._past_sessions)

    async def sessions_held(self, entry_day: date) -> int:
        """Completed sessions of a position that was opened on *entry_day*, counting that day.

        Raises ``IBKRError`` or ``TimeoutError`` if the entry is older than
        the known sessions and IBKR does not provide the rest.
        """
        await self.refresh()
        if self._known_since is None or entry_day < self._known_since:
            older = await self._requests.past_sessions(self.market.calendar.to_ibapi_contract(), entry_day)
            self._known_sessions |= {day for day in older if day < self.market.today()}
            self._known_since = entry_day
        return sessions_held(entry_day, self._known_sessions)

    def is_due(self, frequency: str, day: date) -> bool:
        """Whether strategies with this frequency run on *day*, which is a trading day."""
        return is_due(frequency, day, weekly_day=self._weekly_day, past_sessions=self._past_sessions)

    def last_weekly_run(self, day: date) -> date | None:
        """The newest session before *day* on which weekly strategies ran, if the calendar reaches back that far."""
        return last_weekly_run(day, weekly_day=self._weekly_day, past_sessions=self._past_sessions)

    def sessions_since(self, day: date) -> list[date]:
        """Completed sessions from *day* on."""
        return sorted(session for session in self._past_sessions if session >= day)

    def new_sessions(self, frequency: str, day: date) -> list[date]:
        """Sessions whose bars strategies with this frequency see for the first time on *day*."""
        return new_sessions(frequency, day, weekly_day=self._weekly_day, past_sessions=self._past_sessions)

    def new_sessions_of_other(self, frequency: str, day: date, other: MorningSchedule) -> list[date]:
        """The same for a symbol that they only read, whose market has the calendar *other*."""
        return new_sessions_of_other(
            frequency,
            day,
            weekly_day=self._weekly_day,
            own_sessions=self._past_sessions,
            their_sessions=other.past_sessions,
        )

    # ── Times ────────────────────────────────────────────────────────────

    def deadline(self, day: date) -> datetime:
        """After this, no order for the open of *day* is sent."""
        return self.market.at(day, self._deadline)

    def is_past_deadline(self) -> bool:
        """Whether it is too late for today's open."""
        return datetime.now(UTC) >= self.deadline(self.market.today())

    def can_retry(self) -> bool:
        """Whether there is still time to wait for missing data."""
        return datetime.now(UTC) < self.deadline(self.market.today()) - LAST_RETRY_BEFORE_DEADLINE

    def upcoming_run(self, now: datetime) -> datetime:
        """When the next morning run is planned. A holiday counts only if IBKR has already said so."""
        day = now.astimezone(self.market.zone).date()
        while True:
            at = self.market.at(day, self._wake)
            closed = day.weekday() >= _SATURDAY or (
                self._hours.knows_market(self.market, day) and not self.is_trading_day(day)
            )
            if at > now and not closed:
                return at
            day += timedelta(days=1)

    async def next_run(
        self, after: date | None, already_ran: Callable[[date], bool], *stop: asyncio.Event
    ) -> date | None:
        """Wait for the next morning run after the one of *after*, and return its day.

        A run whose deadline has passed is reported and skipped, never made
        up later in the day. Returns ``None`` once a *stop* event is set.
        """
        day = self.market.today() if after is None else after + timedelta(days=1)
        while True:
            day = max(day, self.market.today())
            if day.weekday() >= _SATURDAY:
                day += timedelta(days=1)
                continue
            if not await sleep_until(self.market.at(day, self._wake), *stop):
                return None
            if day == self.market.today() and await self._refreshed(*stop) and self.is_trading_day(day):
                if not self.is_past_deadline():
                    if self._rates is not None:
                        await self._rates.refresh()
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
                    logger.critical(
                        "No trading calendar of %s from IBKR, so no strategy runs there today: %s",
                        self.market.city,
                        exc,
                        extra=_DOMAIN | alert("strategy_skipped"),
                    )
                    return False
                logger.warning("No trading calendar of %s from IBKR yet: %s", self.market.city, exc, extra=_DOMAIN)
            if not await sleep_or_stop(RETRY_SECONDS, *stop):
                return False

    def _report_missed(self, day: date) -> None:
        session = self._hours.market_session(self.market, day)
        closed = session is not None and datetime.now(UTC) >= session[1]
        logger.log(
            logging.WARNING if closed else logging.CRITICAL,
            "The strategy run of %s was missed: it is past %s in %s. It is not made up.",
            day,
            self._deadline.strftime("%H:%M"),
            self.market.city,
            extra=_DOMAIN if closed else _DOMAIN | alert("strategy_skipped"),
        )
