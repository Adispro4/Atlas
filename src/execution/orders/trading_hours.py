"""Regular trading hours of each symbol, from IBKR's contract details."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.core.markets import US


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.core.markets import Market


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_RANGE = re.compile(r"(\d{8}:\d{4})-(\d{8}:\d{4})")
_CLOSED_DAY = re.compile(r"(\d{8}):CLOSED")

type Session = tuple[datetime, datetime]
"""Open and close of one day, in UTC."""


@dataclass(frozen=True)
class _Hours:
    sessions: dict[date, Session] = field(default_factory=dict)
    known: frozenset[date] = frozenset()
    """Days that IBKR says something about, holidays included."""


_NOTHING = _Hours()


class TradingHours:
    """Answers whether a stock can trade now. Implements ``RTHChecker``.

    TWS lists early and overnight trading among the "liquid" hours, so only
    the part inside the market's regular session counts. A day without such a
    part is a holiday, and a day whose part ends early is a half day. A symbol
    without hours of its own has those of its market.
    """

    def __init__(self, market_of: Callable[[str], Market] = lambda _symbol: US) -> None:
        self._market_of = market_of
        self._symbols: dict[str, _Hours] = {}
        self._markets: dict[str, _Hours] = {}

    def update(self, symbol: str, liquid_hours: str, time_zone: str) -> None:
        """Replace the hours of *symbol* with those from its contract details.

        TWS sends ``20261223:0930-20261223:1600;20261225:CLOSED``. Anything
        else leaves the hours unknown, so those of the market count.
        """
        self._symbols[symbol] = _read(symbol, self._market_of(symbol), liquid_hours, time_zone)

    def update_market(self, market: Market, liquid_hours: str, time_zone: str) -> None:
        """Replace the hours of a whole market."""
        self._markets[market.name] = _read(f"the market {market.name}", market, liquid_hours, time_zone)

    def knows_market(self, market: Market, day: date) -> bool:
        """Whether IBKR has said if *market* opens on *day*."""
        return day in self._markets.get(market.name, _NOTHING).known

    def market_session(self, market: Market, day: date) -> Session | None:
        """Regular open and close of *market* on *day*, or ``None`` if closed or unknown."""
        return self._markets.get(market.name, _NOTHING).sessions.get(day)

    def session(self, symbol: str, day: date) -> Session | None:
        """Regular open and close on *day*, or ``None`` if closed or unknown."""
        own = self._symbols.get(symbol, _NOTHING)
        return own.sessions.get(day) if day in own.known else self.market_session(self._market_of(symbol), day)

    def is_within_rth(self, symbol: str, now_utc: datetime) -> bool:
        """Whether regular trading is open now. ``False`` if the hours are unknown."""
        session = self._session_now(symbol, now_utc)
        return session is not None and session[0] <= now_utc < session[1]

    def next_open_today(self, symbol: str, now_utc: datetime) -> datetime | None:
        """When today's opening auction will be, if it is still to come."""
        session = self._session_now(symbol, now_utc)
        return session[0] if session is not None and now_utc < session[0] else None

    def opens_later_today(self, symbol: str, now_utc: datetime) -> bool:
        """Whether today's opening auction is still to come."""
        return self.next_open_today(symbol, now_utc) is not None

    def _session_now(self, symbol: str, now_utc: datetime) -> Session | None:
        return self.session(symbol, now_utc.astimezone(self._market_of(symbol).zone).date())


def _read(whose: str, market: Market, liquid_hours: str, time_zone: str) -> _Hours:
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
            day = opens.astimezone(market.zone).date()
            known.add(day)
            start, end = max(opens, market.at(day, market.opens)), min(closes, market.at(day, market.closes))
            if start < end:
                sessions[day] = (start, end)
    except (ValueError, ZoneInfoNotFoundError):
        logger.exception("Cannot read the trading hours of %s: %r in %r", whose, liquid_hours, time_zone, extra=_DOMAIN)
        return _NOTHING
    return _Hours(sessions, frozenset(known))


def _parse(text: str, zone: ZoneInfo) -> datetime:
    return datetime.strptime(text, "%Y%m%d:%H%M").replace(tzinfo=zone).astimezone(UTC)
