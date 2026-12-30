"""London hours, which IBKR sends in Central European time and longer than the regular session."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from src.core.markets import LONDON, US
from src.execution.orders.trading_hours import TradingHours


def _hours() -> TradingHours:
    return TradingHours(lambda symbol: LONDON if symbol in {"CSPX", "VUAG"} else US)


def _utc(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=UTC)


def _sent(day: str, closes: str = "1750") -> str:
    compact = day.replace("-", "")
    return f"{compact}:0900-{compact}:{closes}"


@pytest.mark.parametrize(
    ("day", "opens", "closes"),
    [
        ("2026-12-29", "08:00", "16:30"),
        ("2026-07-01", "07:00", "15:30"),
        ("2026-03-10", "08:00", "16:30"),  # New York has moved, Europe not
        ("2026-03-30", "07:00", "15:30"),
        ("2026-10-26", "08:00", "16:30"),  # Europe has moved back, New York not
        ("2026-11-02", "08:00", "16:30"),
    ],
)
def test_the_session_is_0800_to_1630_london_time(day: str, opens: str, closes: str) -> None:
    hours = _hours()
    hours.update("CSPX", _sent(day), "MET")
    assert hours.session("CSPX", date.fromisoformat(day)) == (_utc(day, opens), _utc(day, closes))


def test_a_half_day_and_a_holiday() -> None:
    hours = _hours()
    hours.update("CSPX", f"{_sent('2026-12-31', '1330')};20261228:CLOSED", "MET")
    assert hours.session("CSPX", date(2026, 12, 31)) == (_utc("2026-12-31", "08:00"), _utc("2026-12-31", "12:30"))
    assert hours.session("CSPX", date(2026, 12, 28)) is None
    assert not hours.is_within_rth("CSPX", _utc("2026-12-28", "12:00"))


def test_each_market_is_open_on_its_own_days() -> None:
    hours = _hours()
    hours.update("CSPX", f"20261228:CLOSED;{_sent('2027-01-18')}", "MET")
    hours.update("AAPL", "20261228:0930-20261228:1600;20270118:CLOSED", "US/Eastern")
    assert hours.is_within_rth("AAPL", _utc("2026-12-28", "15:00"))
    assert not hours.is_within_rth("CSPX", _utc("2026-12-28", "15:00"))
    assert hours.is_within_rth("CSPX", _utc("2027-01-18", "15:00"))
    assert not hours.is_within_rth("AAPL", _utc("2027-01-18", "15:00"))


@pytest.mark.parametrize(("market", "has", "has_not"), [(LONDON, "VUAG", "MSFT"), (US, "MSFT", "VUAG")])
def test_a_symbol_without_hours_has_those_of_its_own_market_only(market: object, has: str, has_not: str) -> None:
    hours = _hours()
    zone, text = ("MET", _sent("2026-12-29")) if market is LONDON else ("US/Eastern", "20261229:0930-20261229:1600")
    hours.update_market(market, text, zone)  # type: ignore[arg-type]
    both_open = _utc("2026-12-29", "15:00")
    assert hours.is_within_rth(has, both_open)
    assert not hours.is_within_rth(has_not, both_open)
