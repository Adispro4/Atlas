"""A London market beside the US one: its own run times, strategies, download windows and contract checks."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import time_machine

from src.core.alerts import alert_of
from src.core.config import ExecutionConfig
from src.core.markets import LONDON, US
from src.core.request_ids import RequestIdDispenser
from src.execution.orchestration import instruments, run_window, schedule
from src.execution.orchestration.broker_requests import BrokerRequests
from src.execution.orchestration.daily_runner import DailyRunner
from src.execution.orchestration.instruments import InstrumentFinder
from src.execution.orchestration.release_loader import load_releases
from src.execution.orchestration.schedule import MorningSchedule
from src.execution.orders.price_steps import PriceRules
from src.execution.orders.trading_hours import TradingHours
from tests.unit.execution.orchestration.test_release_loader import _UNIVERSE, _config, _promote


if TYPE_CHECKING:
    from pathlib import Path


_CSPX = {"primary_exchange": "LSEETF", "currency": "USD", "market": "LONDON"}


class _Calendars:
    """Both markets are open every weekday. A missing one does not answer."""

    def __init__(self, *, missing: str = "") -> None:
        self.missing = missing
        self.asked: list[tuple[str, str]] = []

    async def contract_details(self, contract: Any) -> list[dict[str, Any]]:
        self.asked.append((contract.symbol, contract.primaryExchange))
        if contract.symbol == self.missing:
            raise TimeoutError
        day = f"{datetime.now(UTC):%Y%m%d}"
        opens, closes, zone = ("0900", "1750", "MET") if contract.symbol == "CSPX" else ("0930", "1600", "US/Eastern")
        return [{"liquidHours": f"{day}:{opens}-{day}:{closes}", "timeZoneId": zone}]

    async def past_sessions(self, _contract: Any, since: date) -> set[date]:
        days = (since + timedelta(days=n) for n in range((datetime.now(UTC).date() - since).days))
        return {day for day in days if day.weekday() < 5}

    async def daily_bars(self, _contract: Any, _sessions: int) -> list[dict[str, Any]]:
        stamp = datetime(2026, 12, 28, tzinfo=UTC)
        return [{"timestamp": stamp, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}]


def _morning(requests: _Calendars, market: Any) -> MorningSchedule:
    hours = TradingHours()
    return MorningSchedule(requests, hours, ExecutionConfig(), market=market)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("day", "run", "deadline"),
    [("2026-12-29", "07:15", "07:45"), ("2026-07-01", "06:15", "06:45"), ("2026-03-10", "07:15", "07:45")],
)
def test_london_runs_at_0715_and_until_0745_london_time(
    monkeypatch: pytest.MonkeyPatch, day: str, run: str, deadline: str
) -> None:
    waited: list[datetime] = []

    async def sleep_until(target: datetime, *_: asyncio.Event) -> bool:
        waited.append(target)
        return len(waited) == 1

    monkeypatch.setattr(schedule, "sleep_until", sleep_until)
    requests = _Calendars()
    morning = _morning(requests, LONDON)
    last = datetime.fromisoformat(f"{day}T{deadline}").replace(tzinfo=UTC)

    def next_run(now: datetime) -> date | None:
        waited.clear()
        with time_machine.travel(now, tick=False):
            return asyncio.run(morning.next_run(None, lambda _day: False, asyncio.Event()))

    assert next_run(last - timedelta(seconds=1)) == date.fromisoformat(day)
    assert waited == [datetime.fromisoformat(f"{day}T{run}").replace(tzinfo=UTC)]
    assert next_run(last) is None  # missed, and it waits for the next morning
    assert requests.asked[0] == ("CSPX", "LSEETF")


def _strategy(name: str, market: Any) -> Any:
    instrument = SimpleNamespace(symbol=name, schedule="daily", market=market)
    return SimpleNamespace(name=name, instrument=instrument)


def _runner(schedules: dict[str, Any]) -> DailyRunner:
    return DailyRunner(
        schedules=schedules,
        requests=MagicMock(),
        finder=MagicMock(),
        prices=MagicMock(),
        state_persistence=MagicMock(),
        execution_manager=MagicMock(**{"waiting_dry_run_entries.return_value": []}),
        checker=MagicMock(),
    )


def test_each_strategy_runs_on_the_mornings_of_its_own_market_only() -> None:
    def morning(market: Any) -> Any:
        fake = MagicMock(market=market, next_run=AsyncMock(side_effect=[date(2026, 12, 29), None]))
        fake.is_due.return_value = True
        return fake

    runner = _runner({"US": morning(US), "LONDON": morning(LONDON)})
    ran: dict[str, list[str]] = {}

    async def run_morning(its: Any, _day: date, due: list[Any], *_: Any) -> None:
        ran[its.market.name] = [strategy.name for strategy in due]

    runner._run_morning = run_morning  # type: ignore[method-assign]
    strategies = {"us": _strategy("us", US), "uk": _strategy("uk", LONDON)}
    asyncio.run(runner.run(strategies, AsyncMock(), asyncio.Event()))
    assert ran == {"US": ["us"], "LONDON": ["uk"]}


def test_a_missing_london_calendar_does_not_stop_the_us_run(caplog: pytest.LogCaptureFixture) -> None:
    requests = _Calendars(missing="CSPX")
    runner = _runner({"LONDON": _morning(requests, LONDON), "US": _morning(requests, US)})
    ran: list[str] = []

    async def run() -> None:
        stop = asyncio.Event()

        async def run_morning(its: Any, *_: Any) -> None:
            ran.append(its.market.name)
            stop.set()

        runner._run_morning = run_morning  # type: ignore[method-assign]
        await asyncio.wait_for(runner.run({"us": _strategy("us", US)}, AsyncMock(), stop), 5)

    with time_machine.travel("2026-12-29T14:05:00Z", tick=False):
        asyncio.run(run())
    assert ran == ["US"]
    assert "No trading calendar of London" in caplog.text


def test_a_fault_in_london_does_not_stop_the_us_run(caplog: pytest.LogCaptureFixture) -> None:
    london, us = MagicMock(market=LONDON), MagicMock(market=US)
    london.next_run = AsyncMock(side_effect=RuntimeError("a fault"))
    us.next_run = AsyncMock(side_effect=[date(2026, 12, 29), None])
    runner = _runner({"LONDON": london, "US": us})
    runner._run_morning = AsyncMock()  # type: ignore[method-assign]

    asyncio.run(runner.run({}, AsyncMock(), asyncio.Event()))

    assert runner._run_morning.await_count == 1
    assert "Strategies in London no longer run" in caplog.text


# ── Download windows ─────────────────────────────────────────────────────


def _window_config(us_run: str, us_deadline: str) -> Any:
    execution = ExecutionConfig.model_validate(
        {"markets": {"US": {"run": us_run, "deadline": us_deadline}}, "eod_refresh_retry_enabled": False}
    )
    return SimpleNamespace(ibkr=SimpleNamespace(trading_mode="paper"), execution=execution)


@pytest.mark.parametrize(
    ("us", "expected"),
    [
        # London 07:00 to 08:05 and New York 08:45 to 09:40, both local
        (("09:00", "09:20"), [("07:00", "08:05"), ("13:45", "14:40")]),
        # New York 02:45 to 03:40 is 07:45 to 08:40 UTC, which overlaps London's
        (("03:00", "03:20"), [("07:00", "08:40")]),
    ],
)
def test_the_lock_is_held_once_for_each_window_of_the_day(
    monkeypatch: pytest.MonkeyPatch, us: tuple[str, str], expected: list[tuple[str, str]]
) -> None:
    waited: list[datetime] = []

    async def sleep_until(target: datetime, *_: asyncio.Event) -> bool:
        waited.append(target)
        return len(waited) <= 2 * len(expected)

    class _Morning(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 12, 29, 0, 0, tzinfo=UTC)

    lock = MagicMock()
    monkeypatch.setattr(run_window, "sleep_until", sleep_until)
    monkeypatch.setattr(run_window, "datetime", _Morning)
    monkeypatch.setattr(run_window, "run_window_lock", lambda _mode: lock)
    asyncio.run(run_window.hold_run_windows(_window_config(*us), [US, LONDON]))
    times = [f"{moment:%H:%M}" for moment in waited[: 2 * len(expected)]]
    assert list(zip(times[::2], times[1::2], strict=True)) == expected
    assert lock.acquire.call_count == len(expected)


# ── Contract checks ──────────────────────────────────────────────────────

_GOOD = {
    "conId": 1,
    "symbol": "CSPX",
    "secType": "STK",
    "currency": "USD",
    "primaryExchange": "LSEETF",
    "priceMagnifier": 1,
    "validExchanges": "SMART,LSEETF",
    "marketRuleIds": "239,239",
    "liquidHours": "20261229:0900-20261229:1750",
    "timeZoneId": "MET",
}


def _confirm(answer: list[dict[str, Any]]) -> tuple[bool, TradingHours, PriceRules]:
    class _Gateway:
        def register_consumer(self, _name: str, queue: asyncio.Queue[dict[str, Any]], _types: frozenset[str]) -> None:
            self.queue = queue

        def deregister_consumer(self, _name: str) -> None: ...

        async def request_contract_details(self, req_id: int, _contract: Any) -> None:
            for details in answer:
                self.queue.put_nowait({"type": "contract_details", "req_id": req_id, "contract_details": details})
            self.queue.put_nowait({"type": "contract_details_end", "req_id": req_id})

        async def request_market_rule(self, rule_id: int) -> None:
            self.queue.put_nowait({"type": "market_rule", "market_rule_id": rule_id, "steps": [(0.0, 0.01)]})

    execution = ExecutionConfig.model_validate({"listings": {"CSPX": _CSPX}})
    hours, rules = TradingHours(execution.market_of), PriceRules(execution.listing)
    finder = InstrumentFinder(execution, BrokerRequests(_Gateway(), RequestIdDispenser(start_id=1)), hours, rules)
    return asyncio.run(finder.confirm("trend", ["CSPX"], asyncio.Event())), hours, rules


def test_a_good_london_listing_records_its_hours_and_price_steps() -> None:
    found, hours, rules = _confirm([_GOOD])
    assert found
    assert hours.session("CSPX", date(2026, 12, 29)) == (
        datetime(2026, 12, 29, 8, 0, tzinfo=UTC),
        datetime(2026, 12, 29, 16, 30, tzinfo=UTC),
    )
    assert rules.knows("CSPX")
    assert rules.steps("CSPX", Decimal(800)).at(Decimal(800)) == Decimal("0.01")


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ([_GOOD | {"currency": "GBP"}], "is STK in GBP, not a stock or ETF in USD"),
        ([_GOOD, _GOOD | {"conId": 2}], "IBKR has 2 contracts for CSPX"),
        ([_GOOD | {"priceMagnifier": 100}], "in 1/100 USD"),
        ([_GOOD | {"validExchanges": "LSEETF", "marketRuleIds": "239"}], "no price steps of CSPX for SMART"),
        ([_GOOD | {"validExchanges": "", "marketRuleIds": ""}], "no price steps of CSPX for SMART"),
    ],
)
def test_a_london_listing_that_cannot_be_traded_is_not_activated(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answer: list[dict[str, Any]], reason: str
) -> None:
    monkeypatch.setattr(instruments, "_RETRY_SECONDS", 0.0)
    found, _hours, rules = _confirm(answer)
    assert not found
    assert not rules.knows("CSPX")
    assert any(
        r.levelname == "CRITICAL" and "'trend' is not activated" in r.getMessage() and reason in r.getMessage()
        for r in caplog.records
    )


def test_a_release_with_symbols_of_two_markets_is_refused(tmp_path: Path) -> None:
    _promote(tmp_path, "basket", _UNIVERSE)
    loaded = load_releases(_config(tmp_path, "basket", listings={"PEP": _CSPX}))
    assert loaded.trading == {}
    assert loaded.refused["basket"] == "it trades symbols from London and New York, which open at different times"


def test_a_fault_in_a_market_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    london = MagicMock(market=LONDON)
    london.next_run = AsyncMock(side_effect=RuntimeError("a fault"))

    asyncio.run(_runner({"LONDON": london}).run({}, AsyncMock(), asyncio.Event()))

    found = [alert_of(record) for record in caplog.records]
    assert [item for item in found if item is not None] == [("strategy_skipped", None, None)]
