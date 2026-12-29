"""Regular trading hours of each symbol, from IBKR's contract details."""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_ET = ZoneInfo("America/New_York")
_REGULAR_OPEN = time(9, 30)
_REGULAR_CLOSE = time(16, 0)
_RANGE = re.compile(r"(\d{8}:\d{4})-(\d{8}:\d{4})")
_CLOSED_DAY = re.compile(r"(\d{8}):CLOSED")

MARKET_SYMBOL = "SPY"
"""Its hours stand for every symbol without hours of its own: US stocks share one calendar."""

type Session = tuple[datetime, datetime]
"""Open and close of one day, in UTC."""


class TradingHours:
    """Answers whether a US stock can trade now. Implements ``RTHChecker``.

    TWS lists overnight sessions among the "liquid" hours, so only the part
    between 09:30 and 16:00 in New York counts. A day without such a part is
    a holiday, and a day whose part ends early is a half day.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, dict[date, Session]] = {}
        self._known_days: dict[str, set[date]] = {}

    def update(self, symbol: str, liquid_hours: str, time_zone: str) -> None:
        """Replace the hours of *symbol* with those from its contract details.

        TWS sends ``20261223:0930-20261223:1600;20261225:CLOSED``. Anything
        else leaves the hours unknown, so those of ``MARKET_SYMBOL`` count.
        """
        sessions: dict[date, Session] = {}
        known: set[date] = set()
        try:
            zone = ZoneInfo(time_zone)
            for segment in filter(None, (part.strip() for part in re.split("[;,]", liquid_hours))):
                if closed := _CLOSED_DAY.fullmatch(segment):
                    known.add(datetime.strptime(closed[1], "%Y%m%d").replace(tzinfo=UTC).date())
                    continue
                hours = _RANGE.fullmatch(segment)
                if hours is None:
                    msg = f"unexpected hours {segment!r}"
                    raise ValueError(msg)
                opens, closes = _parse(hours[1], zone), _parse(hours[2], zone)
                day = opens.astimezone(_ET).date()
                known.add(day)
                start = max(opens, datetime.combine(day, _REGULAR_OPEN, _ET).astimezone(UTC))
                end = min(closes, datetime.combine(day, _REGULAR_CLOSE, _ET).astimezone(UTC))
                if start < end:
                    sessions[day] = (start, end)
        except (ValueError, ZoneInfoNotFoundError):
            logger.exception(
                "Cannot read the trading hours of %s: %r in %r",
                symbol,
                liquid_hours,
                time_zone,
                extra=_DOMAIN,
            )
            sessions, known = {}, set()
        self._sessions[symbol] = sessions
        self._known_days[symbol] = known

    def knows(self, symbol: str, day: date) -> bool:
        """Whether IBKR has said if *symbol* trades on *day*."""
        return day in self._known_days.get(symbol, set()) or day in self._known_days.get(MARKET_SYMBOL, set())

    def session(self, symbol: str, day: date) -> Session | None:
        """Regular open and close on *day*, or ``None`` if closed or unknown."""
        source = symbol if day in self._known_days.get(symbol, set()) else MARKET_SYMBOL
        return self._sessions.get(source, {}).get(day)

    def is_within_rth(self, symbol: str, now_utc: datetime) -> bool:
        """Whether regular trading is open now. ``False`` if the hours are unknown."""
        session = self.session(symbol, now_utc.astimezone(_ET).date())
        return session is not None and session[0] <= now_utc < session[1]

    def next_open_today(self, symbol: str, now_utc: datetime) -> datetime | None:
        """When today's opening auction will be, if it is still to come."""
        session = self.session(symbol, now_utc.astimezone(_ET).date())
        return session[0] if session is not None and now_utc < session[0] else None

    def opens_later_today(self, symbol: str, now_utc: datetime) -> bool:
        """Whether today's opening auction is still to come."""
        return self.next_open_today(symbol, now_utc) is not None


def _parse(text: str, zone: ZoneInfo) -> datetime:
    return datetime.strptime(text, "%Y%m%d:%H%M").replace(tzinfo=zone).astimezone(UTC)
