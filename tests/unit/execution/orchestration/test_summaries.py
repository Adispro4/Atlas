"""The summaries of the runs and of the day, read from databases that the real code made.

A clock that the test moves stands for the time, and a fake for IBKR's calendar.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.core.config import ExecutionConfig, SystemConfig
from src.core.markets import LONDON, US
from src.execution.operator_control import REMOVED_BY_OPERATOR
from src.execution.orchestration import summaries as summaries_module
from src.execution.orchestration.release_loader import TradingRelease
from src.execution.orchestration.schedule import MorningSchedule
from src.execution.orchestration.summaries import Summaries
from src.execution.orders.execution import _ORDER_AUDIT_DDL, VirtualLedger
from src.execution.orders.trading_hours import TradingHours
from src.execution.state.history import HistoryStore, PortfolioEquity
from src.execution.state.state import StatePersistence
from tests.unit.dashboard.trading_helpers import release
from tests.unit.dashboard.workspace import account_config


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


TUESDAY = date(2026, 12, 29)
_SYMBOLS = {"ko_dip": "KO", "trend": "AAPL", "uk": "VUSA"}


def _utc(day: date, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day.isoformat()}T{clock}+00:00")


class _Calendar:
    """Answers like IBKR for both markets."""

    def __init__(self) -> None:
        self.holidays: set[tuple[str, date]] = set()
        self.early: dict[tuple[str, date], str] = {}
        """Time of an early close, such as ``1300``."""
        self.failures = 0

    def _opens(self, market: str, day: date) -> bool:
        return day.weekday() < 5 and (market, day) not in self.holidays

    async def contract_details(self, contract: Any) -> list[dict[str, Any]]:
        if self.failures:
            self.failures -= 1
            raise TimeoutError
        market = LONDON if contract.symbol == LONDON.calendar.symbol else US
        opens, closes = ("0800", "1630") if market is LONDON else ("0930", "1600")
        parts = []
        for ahead in range(6):
            day = market.today() + timedelta(days=ahead)
            end = self.early.get((market.name, day), closes)
            hours = f"{day:%Y%m%d}:{opens}-{day:%Y%m%d}:{end}" if self._opens(market.name, day) else None
            parts.append(hours or f"{day:%Y%m%d}:CLOSED")
        return [{"liquidHours": ";".join(parts), "timeZoneId": str(market.zone)}]

    async def past_sessions(self, contract: Any, since: date) -> set[date]:
        market = "LONDON" if contract.symbol == LONDON.calendar.symbol else "US"
        today = (LONDON if market == "LONDON" else US).today()
        days = (since + timedelta(days=n) for n in range((today - since).days))
        return {day for day in days if self._opens(market, day)}


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[tuple[datetime, str, str]] = []

    def notify(self, severity: str, event_type: str, message: str, strategy_name: str | None = None) -> None:
        assert severity == "INFO"
        self.sent.append((datetime.now(UTC), event_type, message))

    async def send_alert(self, *_args: Any) -> None:
        raise AssertionError("not used")

    def of(self, event: str) -> list[str]:
        return [message for _at, found, message in self.sent if found == event]


class _Clock:
    """Stands for the waits. It moves on when every part of the summaries waits."""

    def __init__(self, traveller: Any, until: datetime, sleepers: int) -> None:
        self.traveller, self.until, self.sleepers = traveller, until, sleepers
        self.waiting: list[tuple[datetime, asyncio.Future[bool]]] = []

    async def sleep_until(self, target: datetime, *stop: asyncio.Event) -> bool:
        if any(event.is_set() for event in stop):
            return False
        if target <= datetime.now(UTC):
            return True
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.waiting.append((target, future))
        return await future

    async def sleep_or_stop(self, seconds: float, *stop: asyncio.Event) -> bool:
        return await self.sleep_until(datetime.now(UTC) + timedelta(seconds=seconds), *stop)

    async def drive(self, stop: asyncio.Event, task: asyncio.Task[None]) -> None:
        while not task.done():
            await asyncio.sleep(0)
            if len(self.waiting) < self.sleepers:
                continue
            target, future = min(self.waiting, key=lambda item: item[0])
            if target > self.until:
                stop.set()
                for _target, waiting in self.waiting:
                    waiting.set_result(False)
                self.waiting.clear()
                break
            self.waiting.remove((target, future))
            self.traveller.move_to(target)
            future.set_result(True)


class _World:
    """The databases of an account, the calendars and the notifier."""

    def __init__(self, folder: Path) -> None:
        self.state_db, self.audit_db = folder / "state.sqlite", folder / "audit.sqlite"
        raw = account_config("paper", 8421, live_state_db=str(self.state_db), audit_db=str(self.audit_db))
        context: Any = SimpleNamespace(
            config=SystemConfig.model_validate(raw),
            state_db_path=self.state_db,
            audit_db_path=self.audit_db,
            notifier=None,
        )

        async def create() -> None:
            async with StatePersistence(context, VirtualLedger()):
                pass

        asyncio.run(create())
        self.execute(self.audit_db, _ORDER_AUDIT_DDL)
        self.history = HistoryStore(self.audit_db)
        self.calendar = _Calendar()
        self.notifier = _Notifier()
        self.releases: dict[str, TradingRelease] = {}
        self.add_release("ko_dip")
        self.peak: Decimal | None = Decimal(102000)
        self.markets: list[Any] = [US]
        self.order_id = 0

    def add_release(self, name: str, schedule: str = "daily") -> None:
        item = release(name)
        form = replace(item.form, symbols=[_SYMBOLS[name]], schedule=schedule)
        self.releases[name] = TradingRelease(replace(item, form=form), None)  # type: ignore[arg-type]

    def execute(self, database: Path, statement: str, *values: object) -> None:
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(statement, values)

    def at(self, moment: datetime, write: Callable[[], None]) -> None:
        with time_machine.travel(moment, tick=False):
            write()

    def order(
        self, symbol: str, quantity: int, *, action: str = "BUY", status: str = "SUBMITTED", why: str | None = None,
        rebalance_id: str | None = None,
    ) -> int:  # fmt: skip
        self.order_id += 1
        self.execute(
            self.audit_db,
            "INSERT INTO order_audit (order_id, strategy_name, symbol, action, order_type, quantity, status, "
            "remaining_qty, parent_id, timeframe, rejection_reason, rebalance_id, created_at, last_updated_at) "
            "VALUES (?, 'x', ?, ?, 'MKT', ?, ?, ?, 0, '1 day', ?, ?, 'a', 'a')",
            self.order_id, symbol, action, quantity, status, quantity, why, rebalance_id,
        )  # fmt: skip
        return self.order_id

    def state(self, name: str, state: str, reason: str | None = None) -> None:
        self.execute(
            self.state_db,
            "INSERT INTO strategy_state (strategy_name, current_state, transition_reason, last_transition_at) "
            "VALUES (?, ?, ?, 'a')",
            name,
            state,
            reason,
        )

    def trade(self, when: datetime, symbol: str = "KO", quantity: int = 12, **values: Any) -> None:
        self.execute(
            self.state_db,
            "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
            "currency, price_unknown) VALUES ('ko_dip', ?, ?, 'BUY', ?, 63.1, 1, ?, ?)",
            symbol,
            when.isoformat(),
            quantity,
            values.get("currency", "USD"),
            values.get("price_unknown", 0),
        )

    def equity(self, day: date, value: str, at: datetime | None = None) -> None:
        def write() -> None:
            self.history.record_equity(day, [PortfolioEquity("USD", Decimal(value), None, [])])

        self.at(at or _utc(day, "21:14:00"), write)

    def summaries(self) -> Summaries:
        hours = TradingHours()
        schedules = {
            market.name: MorningSchedule(self.calendar, hours, ExecutionConfig(), market=market)  # type: ignore[arg-type]
            for market in self.markets
        }
        return Summaries(
            schedules=schedules,
            releases=self.releases,
            market_of=lambda symbol: LONDON if symbol == "VUSA" else US,
            audit_db=self.audit_db,
            state_db=self.state_db,
            base_currency="USD",
            high_water_mark=lambda: self.peak,
            notifier=self.notifier,
        )

    def run(
        self, monkeypatch: pytest.MonkeyPatch, start: datetime, until: datetime, stop: asyncio.Event | None = None
    ) -> None:
        stop = stop or asyncio.Event()
        with time_machine.travel(start, tick=False) as traveller:
            clock = _Clock(traveller, until, len(self.markets) + 1)
            monkeypatch.setattr(summaries_module, "sleep_until", clock.sleep_until)
            monkeypatch.setattr(summaries_module, "sleep_or_stop", clock.sleep_or_stop)

            async def go() -> None:
                task = asyncio.create_task(self.summaries().run(stop))
                await clock.drive(stop, task)
                await asyncio.wait_for(task, 10)

            asyncio.run(go())


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(tmp_path)


def _day(world: _World, monkeypatch: pytest.MonkeyPatch, day: date = TUESDAY, start: str = "06:00:00") -> None:
    world.run(monkeypatch, _utc(day, start), _utc(day, "23:59:00"))


def _record(world: _World, name: str, outcome: str, *, at: datetime | None = None, **values: Any) -> None:
    values.setdefault("symbol", _SYMBOLS[name])
    world.at(at or _utc(TUESDAY, "14:00:00"), lambda: world.history.record_signal(name, outcome, **values))


def test_run_summary_says_what_was_wanted_and_sent_after_the_deadline(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(world, "ko_dip", "submitted", order_id=world.order("KO", 12), target_quantity=12.0)

    _day(world, monkeypatch)

    assert world.notifier.of("run_summary") == ["New York, Tuesday 2026-12-29\nko_dip: buy 12 KO, order sent"]
    assert world.notifier.sent[0][0] == _utc(TUESDAY, "14:22:00")  # 09:20 in New York, and two minutes


@pytest.mark.parametrize(
    ("outcome", "values", "expected"),
    [
        ("no_signal", {}, "no signal"),
        ("no_signal", {"reason": "the portfolio already matches the target"},
         "no signal: the portfolio already matches the target"),
        ("no_delta", {"target_quantity": 12.0}, "wanted 12 KO, nothing to change"),
        ("rejected", {"target_quantity": 12.0, "reason": "not enough capital"},
         "wanted 12 KO, refused: not enough capital"),
        ("missed", {"reason": "IBKR has no daily bar for 2026-12-28"}, "missed: IBKR has no daily bar for 2026-12-28"),
        ("skipped", {"reason": "kill switch", "target_quantity": 0.0}, "close KO, skipped: kill switch"),
        ("failed", {"reason": "ValueError: x"}, "failed: ValueError: x"),
        ("audit_write_failed", {"target_quantity": -3.0}, "wanted 3 KO short, not sent: audit_write_failed"),
        ("submitted", {"target_quantity": 0.0}, "close KO, order sent"),
        ("queued", {"target_quantity": 5.0}, "wanted 5 KO, handed to the ranking"),
        ("waiting", {"target_quantity": 5.0, "reason": "needs the money from the sells"},
         "wanted 5 KO, waits: needs the money from the sells"),
    ],
)  # fmt: skip
def test_the_words_for_each_outcome(
    world: _World, monkeypatch: pytest.MonkeyPatch, outcome: str, values: dict[str, Any], expected: str
) -> None:
    _record(world, "ko_dip", outcome, **values)

    _day(world, monkeypatch)

    assert world.notifier.of("run_summary")[0].split("\n")[1] == f"ko_dip: {expected}"


def test_the_order_at_ibkr_counts(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add_release("trend")
    refused = world.order("AAPL", 3, action="SELL", status="REJECTED", why="no short sales")
    _record(world, "trend", "submitted", order_id=refused)
    world.order("KO", 7, rebalance_id="r1")
    _record(world, "ko_dip", "queued", rebalance_id="r1", target_quantity=7.0)

    _day(world, monkeypatch)

    assert world.notifier.of("run_summary")[0].split("\n")[1:] == [
        "ko_dip: buy 7 KO, order sent",
        "trend: sell 3 AAPL, refused by IBKR: no short sales",
    ]


def test_the_last_record_of_a_symbol_counts_and_a_long_list_is_cut(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(world, "ko_dip", "waiting", symbol="S0", reason="needs the money", target_quantity=1.0)
    for number in range(13):
        _record(world, "ko_dip", "no_delta", symbol=f"S{number}", target_quantity=1.0)

    _day(world, monkeypatch)

    line = world.notifier.of("run_summary")[0].split("\n")[1]
    assert line.startswith("ko_dip: wanted 1 S0, nothing to change; wanted 1 S1")
    assert line.endswith("; and 3 more")


def test_due_strategies_without_a_record_and_removed_ones(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add_release("trend")
    world.state("trend", "disabled", "too many errors")

    _day(world, monkeypatch)

    assert world.notifier.of("run_summary")[0].split("\n")[1:] == [
        "ko_dip: no record of a run",
        "trend: no run: strategy is disabled",
    ]


def test_a_removed_strategy_is_not_named(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.state("ko_dip", "paused", REMOVED_BY_OPERATOR)

    _day(world, monkeypatch)

    assert world.notifier.of("run_summary") == []
    assert len(world.notifier.of("day_summary")) == 1


def test_no_run_summary_if_no_strategy_is_due(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.releases.clear()
    world.add_release("ko_dip", "weekly")  # Monday, not Tuesday

    _day(world, monkeypatch)

    assert world.notifier.of("run_summary") == []
    assert len(world.notifier.of("day_summary")) == 1


def test_a_record_of_a_strategy_that_is_not_due_is_told(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.releases.clear()
    world.add_release("ko_dip", "weekly")
    _record(world, "ko_dip", "skipped", reason="kill switch")

    _day(world, monkeypatch)

    assert world.notifier.of("run_summary")[0].endswith("ko_dip: skipped: kill switch")


def test_two_markets_give_two_run_summaries_and_one_day_summary(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.markets = [US, LONDON]
    world.add_release("uk")
    _record(world, "uk", "no_signal", at=_utc(TUESDAY, "07:16:00"))

    _day(world, monkeypatch)

    london, new_york = world.notifier.of("run_summary")
    assert london == "London, Tuesday 2026-12-29\nuk: no signal"
    assert new_york == "New York, Tuesday 2026-12-29\nko_dip: no record of a run"
    days = [(at, text) for at, event, text in world.notifier.sent if event == "day_summary"]
    assert [at for at, _text in days] == [_utc(TUESDAY, "21:15:00")]  # after New York, the last to close


def test_a_half_day(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.calendar.early["US", TUESDAY] = "1300"

    _day(world, monkeypatch)

    assert [at for at, event, _text in world.notifier.sent if event == "day_summary"] == [_utc(TUESDAY, "18:15:00")]


def test_holiday_and_weekend_send_nothing(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    friday = date(2027, 1, 1)
    world.calendar.holidays.add(("US", friday))

    world.run(monkeypatch, _utc(friday, "06:00:00"), _utc(date(2027, 1, 3), "23:00:00"))

    assert world.notifier.sent == []


def test_after_the_weekend_it_goes_on(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.run(monkeypatch, _utc(date(2027, 1, 2), "06:00:00"), _utc(date(2027, 1, 4), "23:00:00"))

    assert [event for _at, event, _text in world.notifier.sent] == ["run_summary", "day_summary"]
    assert world.notifier.of("day_summary")[0].startswith("Monday 2027-01-04")


@pytest.mark.parametrize(("start", "events"), [("14:22:00", ["day_summary"]), ("21:15:00", [])])
def test_a_time_that_passed_before_the_start_is_left_out(
    world: _World, monkeypatch: pytest.MonkeyPatch, start: str, events: list[str]
) -> None:
    _day(world, monkeypatch, start=start)

    assert [event for _at, event, _text in world.notifier.sent] == events


def test_day_summary_with_fills_profit_and_the_distance_to_the_peak(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.equity(date(2026, 12, 24), "100000")
    world.equity(date(2026, 12, 28), "100500")
    world.equity(TUESDAY, "100990")
    world.trade(_utc(TUESDAY, "14:30:01"))
    world.trade(_utc(TUESDAY, "15:00:00"), symbol="AAPL", quantity=2, price_unknown=1)
    world.trade(_utc(date(2026, 12, 28), "14:30:01"), symbol="OLD")

    _day(world, monkeypatch)

    assert world.notifier.of("day_summary") == [
        "Tuesday 2026-12-29\nFills:\n"
        "BUY 12 KO at USD 63.10 (ko_dip)\n"
        "BUY 2 AAPL at USD 63.10 (ko_dip, price estimated)\n"
        "Profit or loss of the day: USD +490.00\n"
        "Equity: USD 100,990.00\n"
        "Below the highest value: 0.99%"
    ]


def test_more_than_fifteen_fills(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    for minute in range(17):
        world.trade(_utc(TUESDAY, f"15:{minute:02d}:00"))

    _day(world, monkeypatch)

    lines = world.notifier.of("day_summary")[0].split("\n")
    assert sum(line.startswith("BUY") for line in lines) == 15
    assert "and 2 more" in lines


def test_no_earlier_day_a_new_peak_and_an_old_record(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.equity(TUESDAY, "103000", at=_utc(TUESDAY, "15:00:00"))

    _day(world, monkeypatch)

    assert world.notifier.of("day_summary")[0].split("\n")[1:] == [
        "No fills",
        "Profit or loss of the day: no earlier day",
        "Equity: USD 103,000.00 (recorded at 10:00 New York time)",
        "Below the highest value: 0.00%",
    ]


def test_without_an_equity_today_and_without_a_peak(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.peak = None
    world.equity(date(2026, 12, 28), "100500")

    _day(world, monkeypatch)
    assert world.notifier.of("day_summary")[0].endswith(
        "Equity: not recorded today, so there is no profit or loss either"
    )

    world.notifier.sent.clear()
    world.equity(TUESDAY, "100990")
    _day(world, monkeypatch)
    assert world.notifier.of("day_summary")[0].endswith("Highest value: not known")


def test_a_broken_database_is_logged_and_the_next_day_is_tried(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    good = world.audit_db.read_bytes()
    world.audit_db.write_bytes(b"not a database" * 100)

    _day(world, monkeypatch)
    assert world.notifier.sent == []
    assert "No summary of the run of 2026-12-29" in caplog.text
    assert "No summary of 2026-12-29" in caplog.text

    world.audit_db.write_bytes(good)
    _day(world, monkeypatch, day=date(2026, 12, 30))
    assert len(world.notifier.sent) == 2


def test_a_missing_database_is_not_created(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.audit_db.unlink()

    _day(world, monkeypatch)

    assert world.notifier.sent == []
    assert not world.audit_db.exists()


def test_a_locked_database(world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(summaries_module, "_BUSY_TIMEOUT_SECONDS", 0.05)
    with closing(sqlite3.connect(world.audit_db)) as other:
        other.execute("PRAGMA locking_mode = EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        other.execute("DELETE FROM strategy_signals")

        _day(world, monkeypatch)

    assert world.notifier.sent == []
    assert "database is locked" in caplog.text


def test_a_calendar_that_fails_first_is_asked_again(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.calendar.failures = 3

    _day(world, monkeypatch)

    assert [event for _at, event, _text in world.notifier.sent] == ["run_summary", "day_summary"]
    assert world.notifier.sent[0][0] > _utc(TUESDAY, "14:22:00")


def test_a_calendar_that_never_comes_ends_with_the_day(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world.calendar.failures = 10**9

    world.run(monkeypatch, _utc(TUESDAY, "06:00:00"), _utc(date(2026, 12, 30), "12:00:00"))

    assert world.notifier.sent == []
    assert "No calendar of New York for the summary yet" in caplog.text


def test_a_fault_outside_the_databases_does_not_end_the_task(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> Decimal:
        raise RuntimeError("boom")

    world.equity(TUESDAY, "100990")
    summaries = world.summaries
    monkeypatch.setattr(world, "summaries", lambda: _with_peak(summaries(), broken))

    world.run(monkeypatch, _utc(TUESDAY, "06:00:00"), _utc(date(2026, 12, 30), "23:00:00"))

    assert "No summary of 2026-12-29" in caplog.text
    assert any(text.startswith("Wednesday") for text in world.notifier.of("day_summary"))


def _with_peak(summaries: Summaries, peak: Callable[[], Decimal]) -> Summaries:
    summaries._high_water_mark = peak
    return summaries


@pytest.mark.parametrize("during", ["sleep", "calendar"])
def test_a_stop_ends_it_promptly(world: _World, during: str) -> None:
    if during == "calendar":

        async def never(_contract: Any) -> list[dict[str, Any]]:
            await asyncio.sleep(3600)
            return []

        world.calendar.contract_details = never  # type: ignore[method-assign]

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(world.summaries().run(stop))
        await asyncio.sleep(0.1)
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, 2)

    # Before the day summary of a day whose time has passed, so that the calendar is asked at once.
    start = _utc(TUESDAY, "06:00:00" if during == "sleep" else "14:21:59")
    with time_machine.travel(start, tick=during == "calendar"):
        asyncio.run(go())
    assert world.notifier.sent == []


def test_without_a_market_that_trades_it_ends_at_once(world: _World) -> None:
    world.markets = []

    asyncio.run(asyncio.wait_for(world.summaries().run(asyncio.Event()), 2))
