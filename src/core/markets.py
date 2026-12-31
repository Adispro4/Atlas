"""The stock markets that Atlas trades: facts that no setting may change."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from src.core.contracts import EquityContract


if TYPE_CHECKING:
    from collections.abc import Iterable


__all__: list[str] = ["LONDON", "MARKETS", "US", "Market", "MarketName", "first_to_open"]

type MarketName = Literal["US", "LONDON"]


@dataclass(frozen=True)
class Market:
    """Exchanges that share their hours and holidays."""

    name: MarketName
    city: str
    zone: ZoneInfo
    opens: time
    """Start of the regular session in *zone*. IBKR lists earlier and later trading too, which does not count."""
    closes: time
    bar_final: time
    """From then on, IBKR's daily bar of the same day no longer changes."""
    latest_deadline: time
    """Exchanges stop taking orders for the opening auction shortly after this."""
    opening_exit: tuple[str, str]
    """Order type and time in force of an exit without a price, sent before the open."""
    has_opening_limits: bool
    """Whether a limit order can be for the opening auction only."""
    calendar: EquityContract
    """Its hours and past sessions stand for the whole market."""
    exchange_calendar: str
    """Name in the package ``exchange_calendars``, which backtests use."""

    def today(self) -> date:
        """The date there now."""
        return datetime.now(self.zone).date()

    def at(self, day: date, clock: time) -> datetime:
        """A time of day there, in UTC."""
        return datetime.combine(day, clock, self.zone).astimezone(UTC)

    def last_open(self, now_utc: datetime) -> date:
        """The day whose opening time most recently passed, whether or not the market opened."""
        there = now_utc.astimezone(self.zone)
        return there.date() if there.time() >= self.opens else date.fromordinal(there.toordinal() - 1)


US = Market(
    name="US",
    city="New York",
    zone=ZoneInfo("America/New_York"),
    opens=time(9, 30),
    closes=time(16, 0),
    bar_final=time(16, 15),
    latest_deadline=time(9, 25),
    opening_exit=("MKT", "OPG"),
    has_opening_limits=True,
    calendar=EquityContract(symbol="SPY", primary_exchange="ARCA"),
    exchange_calendar="XNYS",
)
LONDON = Market(
    name="LONDON",
    city="London",
    zone=ZoneInfo("Europe/London"),
    opens=time(8, 0),
    closes=time(16, 30),
    bar_final=time(16, 45),
    latest_deadline=time(7, 49),
    opening_exit=("MKT", "DAY"),  # IBKR has no opening-only orders there, and paper accounts refuse at-auction ones
    has_opening_limits=False,
    calendar=EquityContract(symbol="CSPX", primary_exchange="LSEETF"),
    exchange_calendar="XLON",
)
MARKETS: dict[str, Market] = {market.name: market for market in (US, LONDON)}


def first_to_open(names: Iterable[str]) -> Market:
    """The market that opens first on the same date. The US if there are none."""
    day = datetime.now(UTC).date()
    return min((MARKETS[name] for name in names), key=lambda market: market.at(day, market.opens), default=US)
