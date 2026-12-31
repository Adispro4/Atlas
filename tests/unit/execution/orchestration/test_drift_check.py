"""The drift check, with the real databases and ledger, and IBKR and the clock faked (R73, R94, R101, R103)."""

from __future__ import annotations

import asyncio
import itertools
import json
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
import time_machine

from src.core.config import SystemConfig
from src.core.drift import Expected, Level
from src.core.errors import IBKRError
from src.core.markets import US
from src.core.position_sizes import PositionSizes
from src.execution.orchestration import drift_check as module
from src.execution.orchestration.capital import CapitalAllocator
from src.execution.orchestration.drift_check import DriftCheck
from src.execution.orchestration.release_loader import LoadedReleases, TradingRelease
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate
from src.execution.state.drift_records import DriftRecords, Session
from src.execution.state.state import SHUTDOWN_PAUSE_REASON
from tests.unit.execution.state.test_currency_state import Rates, _context, _open


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from pathlib import Path


DAYS = [date(2026, 12, 29), date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)]
EXPECTED = Expected(
    returns=[float(value) for value in np.random.default_rng(1).normal(0.0005, 0.003, 500)],
    closings=(2, 5),
    slippage_bps=5.0,
)
"""Falls of 2.4% and 3.9% in a year are reached by 20 and 1 of 100 such strategies."""
AUTOMATIC = {"drift_action": "automatic"}
_perm_ids = itertools.count(1000)


@pytest.fixture(autouse=True)
def clock() -> Iterator[time_machine.Coordinates]:
    """17:00 in New York on the first day, when its bar is final."""
    with time_machine.travel(datetime(2026, 12, 29, 22, 0, tzinfo=UTC)) as traveller:
        yield traveller


def _trading_day(day: date) -> bool:
    return day.weekday() < 5 and day != date(2027, 1, 1)


class _Schedule:
    market = US

    async def refresh(self) -> None:
        return None

    def is_trading_day(self, day: date) -> bool:
        return _trading_day(day)

    @property
    def last_session(self) -> date:
        day = US.today() - timedelta(days=1)
        while not _trading_day(day):
            day -= timedelta(days=1)
        return day


class _Requests:
    """IBKR's daily bars, by symbol and day."""

    def __init__(self) -> None:
        self.bars: dict[str, dict[date, tuple[float, float]]] = {}
        self.error: BaseException | None = None
        self.hangs = False
        self.asked = 0

    async def daily_bars(self, contract: Any, _sessions: int) -> list[dict[str, Any]]:
        self.asked += 1
        if self.hangs:
            await asyncio.sleep(60)
        if self.error is not None:
            raise self.error
        return [
            {"timestamp": datetime(day.year, day.month, day.day, tzinfo=UTC), "open": opened, "close": close}
            for day, (opened, close) in self.bars.get(contract.symbol, {}).items()
        ]


@dataclass
class _Bench:
    """A strategy "trend" that works with 20,000 pounds. A pound is a dollar unless a test says otherwise."""

    clock: time_machine.Coordinates
    state: Any
    execution: ExecutionManager
    releases: LoadedReleases
    check: DriftCheck
    requests: _Requests
    notifier: MagicMock
    records: DriftRecords
    day: date = DAYS[0]
    withdrawn: list[str] = field(default_factory=list)

    def go_to(self, day: date) -> None:
        self.day = day
        self.clock.move_to(datetime(day.year, day.month, day.day, 22, 0, tzinfo=UTC))

    def price(self, close: float, *, opened: float | None = None, symbol: str = "AAPL") -> None:
        self.requests.bars.setdefault(symbol, {})[self.day] = (close if opened is None else opened, close)

    def fill(
        self,
        shares: int,
        price: float = 100.0,
        *,
        symbol: str = "AAPL",
        commission: str | None = None,
        perm_id: int | None = None,
        at: str = "14:31",
        reason: str | None = None,
    ) -> None:
        """A fill of today at *at* UTC."""
        number = perm_id or next(_perm_ids)
        self.execution._record_fill(
            strategy_name="trend",
            symbol=symbol,
            action="BUY" if shares > 0 else "SELL",
            fill_qty=Decimal(shares),
            fill_price=Decimal(str(price)),
            perm_id=number,
            sec_type="STK",
            callback={},
            trade_time=datetime.fromisoformat(f"{self.day}T{at}:00+00:00"),
            exec_id=f"exec{next(_perm_ids)}.01",
            commission=None if commission is None else (Decimal(commission), "USD"),
        )
        if reason is not None:
            conn = self.state.get_connection()
            conn.execute(
                "UPDATE strategy_trades SET exit_reason = ?, release_id = 'r1' WHERE perm_id = ?", (reason, number)
            )
            conn.commit()

    async def measure(self, day: date, close: float, *, opened: float | None = None) -> None:
        self.go_to(day)
        self.price(close, opened=opened)
        await self.check.catch_up("trend")
        await asyncio.gather(*self.check._tasks)

    async def start(self) -> None:
        """Buy 190 AAPL at 100, and begin to measure at that close."""
        await self.check.prepare()
        self.fill(190)
        await self.measure(DAYS[0], 100.0)
        self.notifier.reset_mock()

    def rows(self, query: str) -> list[tuple[Any, ...]]:
        return self.state.get_connection().execute(query).fetchall()

    def sessions(self) -> list[Session]:
        return self.records.sessions("trend", "r1")

    def prompts(self) -> list[tuple[Any, ...]]:
        return self.rows("SELECT level, reason, done, answer FROM drift_prompts ORDER BY id")

    def factors(self) -> list[float]:
        return [factor for (factor,) in self.rows("SELECT factor FROM size_changes ORDER BY id")]

    def alerts(self) -> list[tuple[str, str, str]]:
        return [call.args[:3] for call in self.notifier.notify.call_args_list]

    def status(self) -> tuple[str, str | None]:
        record = self.state.strategy_records()["trend"]
        return record.state, record.reason


def _releases(config: SystemConfig, expected: Expected | None, kind: str, release_id: str) -> LoadedReleases:
    form = SimpleNamespace(kind=kind, symbols=["AAPL"], extra_symbols=[])
    release: Any = SimpleNamespace(release_id=release_id, name="trend", form=form, expected=expected)
    strategy: Any = SimpleNamespace(name="trend")
    return LoadedReleases(config, {"trend": TradingRelease(release=release, strategy=strategy)}, {})


@asynccontextmanager
async def _bench(
    tmp_path: Path,
    clock: time_machine.Coordinates,
    *,
    rule: dict[str, Any] | None = None,
    expected: Expected | None = EXPECTED,
    kind: str = "single",
    release_id: str = "r1",
    pound: str = "1",
) -> AsyncIterator[_Bench]:
    config = SystemConfig.model_validate(
        {"capital": {"strategy_weights": {"trend": 0.2}}, "drift": {"strategies": {"trend": rule or {}}}}
    )
    async with _open(tmp_path, Rates(pound)) as (state, ledger):
        context = _context(tmp_path)
        kill = asyncio.Event()
        records = DriftRecords(state.get_connection())
        execution = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=kill,
            risk_gate=RiskGate(config=context.config, kill_switch_event=kill),
            ledger=ledger,
            state_persistence=state,
            sizes=PositionSizes(records),
        )
        execution.initialize_audit_db()
        state.activate_strategy("trend")
        releases = _releases(config, expected, kind, release_id)
        requests, notifier = _Requests(), MagicMock()
        check = DriftCheck(
            config=config,
            releases=releases,
            schedules={US.name: _Schedule()},  # type: ignore[dict-item]
            state=state,
            execution_manager=execution,
            allocator=CapitalAllocator(config, ledger, kill),
            equity_provider=SimpleNamespace(get_equity=AsyncMock(return_value=Decimal(100_000))),  # type: ignore[arg-type]
            requests=requests,  # type: ignore[arg-type]
            notifier=notifier,
        )
        bench = _Bench(clock, state, execution, releases, check, requests, notifier, records)

        async def withdraw(name: str) -> list[str]:
            bench.withdrawn.append(name)
            return []

        execution.withdraw_entries = withdraw  # type: ignore[method-assign]
        yield bench


def _with(tmp_path: Path, clock: time_machine.Coordinates, body: Callable[[_Bench], Any], **kwargs: Any) -> None:
    async def run() -> None:
        async with _bench(tmp_path, clock, **kwargs) as bench:
            await body(bench)

    asyncio.run(run())


# ── Measuring ────────────────────────────────────────────────────────────


def test_the_first_check_begins_and_the_next_one_compares(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        (first,) = bench.sessions()
        assert (first.day, first.begins, first.daily_return, first.capital) == (DAYS[0], True, None, 20_000.0)

        await bench.measure(DAYS[1], 99.0)

        second = bench.sessions()[-1]
        assert second.daily_return == pytest.approx(-190 / 20_000)
        assert (second.fall, second.highest_on, second.level) == (pytest.approx(0.0095), DAYS[0], Level.AS_EXPECTED)
        assert bench.prompts() == []
        assert bench.alerts() == []

    _with(tmp_path, clock, body)


def test_a_measured_session_is_not_asked_for_again(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        asked = bench.requests.asked
        await bench.check.catch_up("trend")
        bench.clock.move_to(datetime(2026, 12, 30, 15, 0, tzinfo=UTC))  # the next day, before its close
        await bench.check.catch_up("trend")
        assert bench.requests.asked == asked
        assert len(bench.sessions()) == 1

    _with(tmp_path, clock, body)


def test_the_days_on_which_atlas_was_off_are_one_step(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[4], 98.0)
        assert [session.day for session in bench.sessions()] == [DAYS[0], DAYS[4]]
        assert bench.sessions()[-1].daily_return == pytest.approx(-380 / 20_000)

    _with(tmp_path, clock, body)


def test_commissions_and_money_taken_count(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.go_to(DAYS[1])
        bench.fill(-90, 110.0, commission="20", reason="signal")
        await bench.measure(DAYS[1], 100.0)
        assert bench.sessions()[-1].daily_return == pytest.approx((90 * 10 - 20) / 20_000)

    _with(tmp_path, clock, body)


def test_a_half_size_position_counts_as_a_full_one(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.check.prepare()
        sizes = bench.execution.sizes
        sizes.set_factor("trend", Decimal("0.5"))
        sizes.remember("trend", "AAPL", sizes.scaled("trend", "AAPL", Decimal(0), Decimal(190)))
        bench.fill(95)
        await bench.measure(DAYS[0], 100.0)
        await bench.measure(DAYS[1], 99.0)
        assert bench.sessions()[-1].daily_return == pytest.approx(-190 / 20_000)

    _with(tmp_path, clock, body)


def test_several_currencies_are_counted_in_the_base_currency(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.check.prepare()
        bench.fill(100, 100.0)
        bench.fill(100, 80.0, symbol="VUAG")
        bench.price(80.0, symbol="VUAG")
        await bench.measure(DAYS[0], 100.0)
        bench.go_to(DAYS[1])
        bench.price(70.0, symbol="VUAG")
        await bench.measure(DAYS[1], 90.0)
        session = bench.sessions()[-1]
        assert session.totals == pytest.approx({"AAPL": -800.0, "VUAG": -1000.0})
        assert session.daily_return == pytest.approx(-1800 / 20_000)

    _with(tmp_path, clock, body, pound="1.25")


# ── Without a price ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error",
    [None, IBKRError(0, "transient", "pacing"), TimeoutError(), RuntimeError("unexpected"), KeyError("x")],
    ids=["no bar", "ibkr", "timeout", "unexpected", "key"],
)
def test_a_check_that_fails_alerts_and_leaves_trading_alone(
    tmp_path: Path, clock: time_machine.Coordinates, error: BaseException | None
) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.go_to(DAYS[1])
        bench.requests.error = error

        await bench.check.catch_up("trend")

        ((severity, event, text),) = bench.alerts()
        assert (severity, event) == ("HIGH", "limits_unchecked")
        assert "'trend'" in text
        assert bench.status() == ("active", "activation")
        assert len(bench.sessions()) == 1

        bench.requests.error = None
        await bench.measure(DAYS[1], 99.0)
        assert len(bench.sessions()) == 2

    _with(tmp_path, clock, body)


@pytest.mark.parametrize("bar", [(0.0, 100.0), (100.0, 0.0), (float("nan"), 100.0)])
def test_a_bar_without_a_price_is_none(
    tmp_path: Path, clock: time_machine.Coordinates, bar: tuple[float, float]
) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.go_to(DAYS[1])
        bench.price(bar[1], opened=bar[0])
        await bench.check.catch_up("trend")
        assert "IBKR has no daily bar of AAPL for 2026-12-30" in bench.alerts()[0][2]
        assert len(bench.sessions()) == 1

    _with(tmp_path, clock, body)


def test_a_morning_run_does_not_wait_for_ever(
    tmp_path: Path, clock: time_machine.Coordinates, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "_CATCH_UP_SECONDS", 0.05)

    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.go_to(DAYS[1])
        bench.requests.hangs = True
        await asyncio.wait_for(bench.check.catch_up("trend"), 5)
        assert "IBKR did not answer in time" in bench.alerts()[0][2]

    _with(tmp_path, clock, body)


def test_without_capital_nothing_is_measured(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        bench.check._equity.get_equity = AsyncMock(return_value=Decimal(0))  # type: ignore[method-assign]
        await bench.check.prepare()
        await bench.check.catch_up("trend")
        assert "it has no capital" in bench.alerts()[0][2]
        assert bench.sessions() == []

    _with(tmp_path, clock, body)


def test_a_strategy_that_does_not_trade_is_left_alone(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.check.catch_up("unknown")
        assert bench.requests.asked == 0
        assert bench.alerts() == []

    _with(tmp_path, clock, body)


async def _run_until(bench: _Bench, condition: Callable[[], Any]) -> None:
    """Run the task of the markets until *condition*, then stop it."""
    stop = asyncio.Event()
    task = asyncio.create_task(bench.check.run(stop))
    for _ in range(500):
        if condition():
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert condition()


def test_it_tries_again_and_alerts_once_after_an_hour(
    tmp_path: Path, clock: time_machine.Coordinates, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "RETRY_SECONDS", 0.01)

    async def body(bench: _Bench) -> None:
        bench.fill(190)
        await _run_until(bench, lambda: bench.requests.asked >= module._TRIES_BEFORE_ALERT + 3)
        assert [event for _, event, _ in bench.alerts()] == ["limits_unchecked"]
        bench.price(100.0)
        await _run_until(bench, bench.sessions)

    _with(tmp_path, clock, body)


def test_a_fault_of_the_task_ends_only_the_check(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        bench.check._next_check = MagicMock(side_effect=RuntimeError("broken"))  # type: ignore[method-assign]
        await asyncio.wait_for(bench.check.run(asyncio.Event()), 5)
        ((_, event, text),) = bench.alerts()
        assert event == "limits_unchecked"
        assert "It ended in New York until the next start: RuntimeError: broken" in text

    _with(tmp_path, clock, body)


# ── What follows from a fall ─────────────────────────────────────────────


def test_a_fall_is_told_once_and_nothing_else_happens(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 97.0)
        await bench.measure(DAYS[2], 97.0)

        ((level, reason, done, answer),) = bench.prompts()
        assert (level, done, answer) == (1, None, None)
        assert reason.startswith("It has fallen 2.8% from its highest point on 29 December 2026 and lost 570 GBP")
        assert "only 20 would fall this far in a year" in reason
        assert [alert[:2] for alert in bench.alerts()] == [("HIGH", "drift")]
        assert "keep trading, pause it, or change it" in bench.alerts()[0][2]
        assert bench.status()[0] == "active"
        assert bench.factors() == []
        assert bench.withdrawn == []

    _with(tmp_path, clock, body)


def test_automatic_halves_then_pauses(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 97.0)
        assert bench.factors() == [0.5]
        assert bench.execution.sizes.factor("trend") == Decimal("0.5")
        assert "new positions get half their size" in bench.prompts()[0][2]
        assert bench.status()[0] == "active"

        await bench.measure(DAYS[2], 95.0)

        assert bench.status() == ("paused", "drift check: fall of 4.7%, limit 3.9%")
        assert bench.withdrawn == ["trend"]
        assert [(row[0], row[3]) for row in bench.prompts()] == [(1, "replaced"), (2, None)]
        assert "It is paused and opens nothing" in bench.prompts()[-1][2]
        assert bench.alerts()[-1][0] == "CRITICAL"
        assert "pause it" not in bench.alerts()[-1][2]
        assert bench.factors() == [0.5]

    _with(tmp_path, clock, body, rule=AUTOMATIC)


def test_half_size_ends_when_half_of_the_fall_is_made_up(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 97.0)
        await bench.measure(DAYS[2], 99.0)
        assert bench.factors() == [0.5, 1.0]
        assert bench.execution.sizes.factor("trend") == 1
        assert bench.alerts()[-1][:2] == ("INFO", "drift")

    _with(tmp_path, clock, body, rule=AUTOMATIC)


@pytest.mark.parametrize(("targets", "says"), [([500.0, -1.0], True), ([2.0], False), ([], False)])
def test_it_says_if_half_of_its_size_is_less_than_one_share(
    tmp_path: Path, clock: time_machine.Coordinates, targets: list[float], says: bool
) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        with sqlite3.connect(tmp_path / "audit.sqlite") as audit:
            audit.executemany(
                "INSERT INTO strategy_signals (recorded_at, strategy_name, strategy_type, symbol, target_quantity, "
                "outcome) VALUES ('2026-12-29', 'trend', 'single_symbol', 'AAPL', ?, 'submitted')",
                [(target,) for target in targets],
            )
        await bench.measure(DAYS[1], 97.0)
        assert ("less than one share" in bench.prompts()[0][2]) is says, "only the newest signal counts"

    _with(tmp_path, clock, body, rule=AUTOMATIC)


def test_entries_that_may_still_fill_are_alerted(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        bench.execution.withdraw_entries = AsyncMock(return_value=["AAPL"])  # type: ignore[method-assign]
        await bench.start()
        await bench.measure(DAYS[1], 95.0)
        assert "entry orders in AAPL are cancelled" in bench.alerts()[-1][2]
        assert bench.alerts()[-1][0] == "CRITICAL"

    _with(tmp_path, clock, body, rule=AUTOMATIC)


def test_a_strategy_that_is_paused_already_stays_as_it_is(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.state.transition_state("trend", "paused", reason="paused by the operator")
        since = bench.state.strategy_records()["trend"].since

        await bench.measure(DAYS[1], 95.0)

        assert bench.status() == ("paused", "paused by the operator")
        assert bench.state.strategy_records()["trend"].since == since
        assert bench.withdrawn == []
        assert bench.prompts()[0][2] is None
        assert bench.alerts()[-1][0] == "HIGH"

    _with(tmp_path, clock, body, rule=AUTOMATIC)


def test_one_paused_by_the_last_shutdown_is_paused_for_the_fall(
    tmp_path: Path, clock: time_machine.Coordinates
) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.state.transition_state("trend", "paused", reason=SHUTDOWN_PAUSE_REASON)
        await bench.measure(DAYS[1], 95.0)
        state, reason = bench.status()
        assert state == "paused"
        assert reason is not None
        assert reason.startswith("drift check: ")

    _with(tmp_path, clock, body, rule=AUTOMATIC)


# ── A release without figures from research ──────────────────────────────


def test_without_figures_it_measures_but_never_judges(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 50.0)
        session = bench.sessions()[-1]
        assert (session.fall, session.limits, session.level) == (pytest.approx(0.475), None, Level.AS_EXPECTED)
        assert bench.prompts() == []
        assert bench.factors() == []
        assert bench.status()[0] == "active"
        assert bench.rows("SELECT * FROM drift_orders") == []

    _with(tmp_path, clock, body, expected=None, rule=AUTOMATIC)


def test_without_figures_its_own_fall_for_a_pause_still_counts(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 96.0)
        assert bench.status()[0] == "active"
        await bench.measure(DAYS[2], 94.0)
        assert bench.status() == ("paused", "drift check: fall of 5.6%, limit 5%")
        assert bench.factors() == []
        assert len(bench.prompts()) == 1

    _with(tmp_path, clock, body, expected=None, rule=AUTOMATIC | {"pause_at_fall_pct": 5})


# ── At the start ─────────────────────────────────────────────────────────


def test_a_new_release_begins_anew_and_closes_old_prompts(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def old(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 97.0)
        assert bench.prompts()[0][3] is None

    async def new(bench: _Bench) -> None:
        await bench.check.prepare()
        assert bench.prompts()[0][3] == "replaced"
        await bench.measure(DAYS[2], 97.0)
        (first,) = bench.records.sessions("trend", "r2")
        assert first.begins

    _with(tmp_path, clock, old)
    _with(tmp_path, clock, new, release_id="r2")


def test_resuming_after_the_check_begins_anew(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 97.0)
        await bench.measure(DAYS[2], 95.0)
        bench.state.resume_strategy("trend")

        await bench.measure(DAYS[3], 95.0)

        assert bench.sessions()[-1].begins
        assert bench.factors() == [0.5, 1.0]
        assert bench.status()[0] == "active"
        assert bench.prompts()[-1][3] == "replaced"

    _with(tmp_path, clock, body, rule=AUTOMATIC)


@pytest.mark.parametrize("kind", ["single", "universe"])
@pytest.mark.parametrize("rule", [{}, AUTOMATIC], ids=["alert", "automatic"])
def test_changing_to_alert_gives_the_full_size_back(
    tmp_path: Path, clock: time_machine.Coordinates, rule: dict[str, Any], kind: str
) -> None:
    async def body(bench: _Bench) -> None:
        bench.records.change_size("trend", Decimal("0.5"), "a fall")
        bench.state.get_connection().commit()
        bench.execution.sizes.set_factor("trend", Decimal("0.5"))
        bench.execution.sizes.fill_up = MagicMock()  # type: ignore[method-assign]

        await bench.check.prepare()

        if rule:
            assert bench.factors() == [0.5]
            assert bench.execution.sizes.factor("trend") == Decimal("0.5")
        else:
            assert bench.factors() == [0.5, 1.0]
            assert bench.execution.sizes.factor("trend") == 1
            assert bench.alerts()[0][:2] == ("INFO", "drift")
            assert bench.execution.sizes.fill_up.call_count == (kind == "universe")

    _with(tmp_path, clock, body, rule=rule, kind=kind)


def test_limits_that_cannot_be_worked_out_do_not_stop_the_start(
    tmp_path: Path, clock: time_machine.Coordinates, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "limits_of", MagicMock(side_effect=MemoryError))

    async def body(bench: _Bench) -> None:
        await bench.start()
        await bench.measure(DAYS[1], 90.0)
        assert bench.sessions()[-1].limits is None
        assert bench.status()[0] == "active"

    _with(tmp_path, clock, body, rule=AUTOMATIC)


# ── Slippage ─────────────────────────────────────────────────────────────


def _order(
    bench: _Bench,
    perm_id: int,
    *,
    order_type: str = "LMT",
    parent: int | None = None,
    stop: float | None = None,
    reason: str | None = None,
    created: str = "13:00",
) -> None:
    """An order of ours of today, decided at *created* UTC. The market opens at 14:30."""
    at = f"{bench.day}T{created}:00+00:00"
    conn = bench.execution._get_audit_conn()
    conn.execute(
        "INSERT INTO order_audit (order_id, perm_id, strategy_name, symbol, action, order_type, quantity, aux_price, "
        "status, remaining_qty, parent_id, exit_reason, timeframe, created_at, last_updated_at) "
        "VALUES (?, ?, 'trend', 'AAPL', 'BUY', ?, 10, ?, 'FILLED', 0, ?, ?, '1 day', ?, ?)",
        (perm_id, perm_id, order_type, stop, parent, reason, at, at),
    )
    conn.commit()


@pytest.mark.parametrize(
    ("order", "side", "price", "opened", "reference"),
    [
        ({}, 1, 101.0, 100.0, 100.0),
        ({}, -1, 99.0, 100.0, 100.0),
        ({"order_type": "STP", "parent": 5, "stop": 90.0}, -1, 89.0, 95.0, 90.0),
        ({"order_type": "STP", "parent": 5, "stop": 90.0}, -1, 84.0, 85.0, 85.0),
        ({"order_type": "STP", "parent": 5, "stop": 110.0}, 1, 111.0, 105.0, 110.0),
        ({"order_type": "STP", "parent": 5, "stop": 110.0}, 1, 116.0, 115.0, 115.0),
        ({"order_type": "STP LMT", "stop": 105.0}, 1, 105.2, 100.0, 105.0),
        ({"order_type": "STP", "stop": 105.0}, 1, 107.0, 106.0, 106.0),
        ({"order_type": "STP LMT", "stop": 95.0}, -1, 94.8, 100.0, 95.0),
    ],
    ids=[
        "buy at open",
        "sell at open",
        "stop of a long",
        "gap below",
        "stop of a short",
        "gap above",
        "breakout",
        "opens beyond it",
        "breakdown",
    ],
)
def test_a_fill_is_compared_with_the_price_of_the_backtest(
    tmp_path: Path,
    clock: time_machine.Coordinates,
    order: dict[str, Any],
    side: int,
    price: float,
    opened: float,
    reference: float,
) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.go_to(DAYS[1])
        _order(bench, 7, **order)
        bench.fill(side * 4, price - 0.5, perm_id=7)
        bench.fill(side * 6, price + 1 / 3, perm_id=7)

        await bench.measure(DAYS[1], opened, opened=opened)

        ((got_reference, paid, cost, assumed),) = bench.rows(
            "SELECT reference_price, fill_price, cost_bps, assumed_bps FROM drift_orders"
        )
        assert (got_reference, assumed) == (reference, 5.0)
        assert paid == pytest.approx(price)
        assert cost == pytest.approx(side * (price - reference) / reference * 10_000, abs=0.01)

    _with(tmp_path, clock, body)


@pytest.mark.parametrize(
    "order",
    [
        {"reason": "operator"},
        {"reason": "kill_switch"},
        {"reason": "outside"},
        {"reason": "take_profit"},
        {"parent": 5},
        {"created": "14:30"},
        {"created": "15:00"},
    ],
    ids=["operator", "kill switch", "outside", "take profit", "target", "at the open", "after the open"],
)
def test_fills_that_the_backtest_has_no_price_for_do_not_count(
    tmp_path: Path, clock: time_machine.Coordinates, order: dict[str, Any]
) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        bench.go_to(DAYS[1])
        _order(bench, 7, **order)
        bench.fill(10, 101.0, perm_id=7)
        bench.fill(1, 101.0, perm_id=8)  # an order that is not ours

        await bench.measure(DAYS[1], 100.0)

        assert bench.rows("SELECT * FROM drift_orders") == []

    _with(tmp_path, clock, body)


# ── Other signs ──────────────────────────────────────────────────────────


def _history(bench: _Bench, sessions: int, *, spacing: int = 1, blocked: bool = False) -> None:
    """A first check and *sessions* later ones before today, every *spacing* trading days."""
    days: list[date] = []
    day = DAYS[0]
    while len(days) <= sessions * spacing:
        day -= timedelta(days=1)
        if _trading_day(day):
            days.append(day)
    chosen = days[::spacing][: sessions + 1][::-1]
    with bench.state.get_connection():
        for number, past in enumerate(chosen):
            bench.records.add_session(
                "trend",
                "r1",
                Session(
                    past,
                    20_000.0,
                    {},
                    begins=number == 0,
                    daily_return=None if number == 0 else 0.0,
                    could_open=not (blocked and number == 5),
                    score=1.0 if number == sessions else None,
                ),
            )


@pytest.mark.parametrize(
    ("past", "options", "sign"),
    [
        (62, {}, True),
        (61, {}, False),
        (62, {"blocked": True}, False),
        (62, {"spacing": 2}, False),
    ],
    ids=["63 sessions", "62 sessions", "one on which it could not open", "days on which Atlas was off"],
)
def test_closings_are_judged_only_after_63_sessions_on_which_it_could_open(
    tmp_path: Path, clock: time_machine.Coordinates, past: int, options: dict[str, Any], sign: bool
) -> None:
    async def body(bench: _Bench) -> None:
        await bench.check.prepare()
        _history(bench, past, **options)
        await bench.check.catch_up("trend")

        session = bench.sessions()[-1]
        assert bool(session.signs) is sign
        if sign:
            assert "not once in 63 sessions" in session.signs[0]
            assert (session.level, len(bench.prompts())) == (Level.LOOK, 1)
            assert bench.factors() == []

    _with(tmp_path, clock, body, rule=AUTOMATIC)


def test_closings_within_the_range_are_no_sign(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.check.prepare()
        _history(bench, 62)
        bench.fill(20)
        bench.fill(-10, reason="signal")
        bench.fill(-10, reason="stop_loss")  # the same symbol and day, so one closing
        bench.go_to(DAYS[0] - timedelta(days=1))
        bench.fill(5)
        bench.fill(-5, reason="signal")
        bench.go_to(DAYS[0])
        await bench.check.catch_up("trend")
        assert bench.sessions()[-1].signs == []

    _with(tmp_path, clock, body)


@pytest.mark.parametrize(("days", "scored"), [(90, False), (91, True)])
def test_the_score_is_worked_out_every_91_days(
    tmp_path: Path, clock: time_machine.Coordinates, days: int, scored: bool
) -> None:
    poor = Expected(returns=[-value for value in EXPECTED.returns], closings=None, slippage_bps=5.0)

    async def body(bench: _Bench) -> None:
        await bench.check.prepare()
        with bench.state.get_connection():
            first = Session(DAYS[0] - timedelta(days=days), 20_000.0, {}, begins=True)
            bench.records.add_session("trend", "r1", first)
        await bench.check.catch_up("trend")

        session = bench.sessions()[-1]
        assert (session.score is not None) is scored
        assert any("confidence score" in sign for sign in session.signs) is scored

    _with(tmp_path, clock, body, expected=poor)


def test_a_damaged_row_is_a_fault_of_the_check_only(tmp_path: Path, clock: time_machine.Coordinates) -> None:
    async def body(bench: _Bench) -> None:
        await bench.start()
        conn = bench.state.get_connection()
        conn.execute("UPDATE drift_sessions SET totals = ?", (json.dumps({})[:-1],))
        conn.commit()
        bench.go_to(DAYS[1])
        await bench.check.catch_up("trend")
        assert bench.alerts()[0][1] == "limits_unchecked"
        assert bench.status()[0] == "active"

    _with(tmp_path, clock, body)
