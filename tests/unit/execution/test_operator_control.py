"""What the operator can do to a running trading process (dashboard plan R28, R29, R65, R97, R98).

The state database is the real one, so that the moves between states are real.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.live_api import CommandRefusedError, ConnectionStatus, UnknownStrategyError
from src.core.markets import LONDON, US
from src.execution import operator_control as module
from src.execution.operator_control import OperatorControl
from src.execution.orchestration.release_loader import LoadedReleases, TradingRelease
from src.execution.orders.execution import AuditedOrder
from src.execution.orders.prices import PriceBook
from src.execution.state.outside_changes import Difference, OutsideChanges
from src.execution.state.state import SHUTDOWN_PAUSE_REASON
from tests.unit.execution.state.test_currency_state import _open


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from src.execution.orders.execution import VirtualLedger
    from src.execution.state.state import StatePersistence


_NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)


def _order(strategy: str, symbol: str = "AAPL", *, parent: int | None = None, order_type: str = "LMT") -> AuditedOrder:
    return AuditedOrder(
        order_id=1,
        perm_id=None,
        strategy_name=strategy,
        symbol=symbol,
        action="BUY",
        quantity=10.0,
        filled_qty=0.0,
        status="SUBMITTED",
        parent_id=parent,
        limit_price=100.0,
        aux_price=None,
        order_type=order_type,
        timeframe="1 day",
    )


class _Execution:
    def __init__(self, ledger: VirtualLedger) -> None:
        self.ledger = ledger
        self.is_killed = False
        self.orders: list[AuditedOrder] = []
        self.withdrawn: list[str] = []
        self.unconfirmed: list[str] = []
        self.on_withdraw: Callable[[], None] | None = None
        self.on_restore: Callable[[], None] | None = None
        self.restored = 0

    def working_orders(self, strategy_name: str | None = None, symbol: str | None = None) -> list[AuditedOrder]:
        return [
            order
            for order in self.orders
            if strategy_name in (None, order.strategy_name) and symbol in (None, order.symbol)
        ]

    async def withdraw_entries(self, strategy_name: str) -> list[str]:
        self.withdrawn.append(strategy_name)
        if self.on_withdraw is not None:
            self.on_withdraw()
        return list(self.unconfirmed)

    async def restore_protection(self) -> None:
        self.restored += 1
        if self.on_restore is not None:
            self.on_restore()


@dataclass
class _Runner:
    names: set[str]
    running: set[str] = field(default_factory=set)
    ready: bool = True
    starts: bool = True
    hangs: bool = False
    started: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)

    def serves(self, strategy_name: str) -> bool:
        return strategy_name in self.names

    def runs(self, strategy_name: str) -> bool:
        return strategy_name in self.running

    async def start(self, strategy_name: str) -> bool:
        self.started.append(strategy_name)
        if self.hangs:
            await asyncio.sleep(60)
        if self.starts:
            self.running.add(strategy_name)
        return self.starts

    async def drop(self, strategy_name: str) -> None:
        self.dropped.append(strategy_name)
        self.running.discard(strategy_name)


class _Shutdown:
    def __init__(self) -> None:
        self.shutdown_in_progress = False
        self.calls: list[tuple[str, str, str | None]] = []

    async def initiate(self, mode: str, *, trigger: str = "programmatic", reason: str | None = None) -> None:
        self.calls.append((mode, trigger, reason))
        self.shutdown_in_progress = True


@dataclass
class _Schedule:
    market: Any
    at: datetime

    def upcoming_run(self, now: datetime) -> datetime:
        return self.at


def _release(name: str, *symbols: str, kind: str = "single", no_entries: str | None = None) -> TradingRelease:
    form = SimpleNamespace(kind=kind, symbols=list(symbols or ("AAPL",)), extra_symbols=[])
    release: Any = SimpleNamespace(release_id=f"id-{name}", name=name, form=form)
    strategy: Any = SimpleNamespace(name=name)
    return TradingRelease(release=release, strategy=strategy, no_entries=no_entries)


@dataclass
class _Atlas:
    control: OperatorControl
    state: StatePersistence
    execution: _Execution
    runner: _Runner
    idle: _Runner
    shutdown: _Shutdown
    releases: LoadedReleases
    breaker: SimpleNamespace
    connection: SimpleNamespace
    changes: OutsideChanges
    prices: PriceBook

    def start(self, name: str = "trend") -> None:
        """As a normal start of Atlas leaves a strategy."""
        assert self.state.activate_strategy(name)
        self.runner.running.add(name)

    def stop_after_errors(self, times: int = 1, name: str = "trend") -> None:
        self.start(name)
        for number in range(times):
            if number:
                assert self.state.resume_strategy(name)
            self.state.transition_state(name, "isolated", reason="boom")
        self.runner.running.discard(name)

    def hold(self, name: str = "trend", symbol: str = "AAPL", quantity: str = "100") -> None:
        self.execution.ledger.on_fill(
            strategy_name=name,
            symbol=symbol,
            fill_qty=Decimal(quantity),
            fill_price=Decimal("100.50"),
            perm_id=1,
            timestamp=_NOW,
        )

    def record(self, name: str = "trend") -> tuple[str, str | None]:
        record = self.state.strategy_records()[name]
        return record.state, record.reason


@asynccontextmanager
async def _atlas(
    tmp_path: Path,
    *,
    trading: dict[str, TradingRelease] | None = None,
    refused: dict[str, str] | None = None,
    schedules: list[_Schedule] | None = None,
    config: SystemConfig | None = None,
) -> AsyncIterator[_Atlas]:
    async with _open(tmp_path) as (state, ledger):
        config = config or SystemConfig()
        if trading is None:
            trading = {"trend": _release("trend")}
        releases = LoadedReleases(config, trading, refused or {})
        execution = _Execution(ledger)
        runner, idle = _Runner(set(trading)), _Runner(set())
        shutdown = _Shutdown()
        breaker = SimpleNamespace(is_halted=False)
        connection = SimpleNamespace(connected=True)
        connection.status = lambda: ConnectionStatus(connected=connection.connected, since=_NOW)
        changes = OutsideChanges(ledger=ledger, state=state, execution_manager=execution)  # type: ignore[arg-type]
        prices = PriceBook(gateway=MagicMock())
        control = OperatorControl(
            config=config,
            releases=releases,
            runners=[runner, idle],
            state=state,
            execution_manager=execution,  # type: ignore[arg-type]
            shutdown_manager=shutdown,  # type: ignore[arg-type]
            daily_breaker=breaker,  # type: ignore[arg-type]
            connection=connection,  # type: ignore[arg-type]
            schedules=schedules or [],  # type: ignore[arg-type]
            outside_changes=changes,
            prices=prices,
        )
        yield _Atlas(control, state, execution, runner, idle, shutdown, releases, breaker, connection, changes, prices)


def _with(tmp_path: Path, body: Callable[[_Atlas], Any], **kwargs: Any) -> None:
    async def run() -> None:
        async with _atlas(tmp_path, **kwargs) as atlas:
            await body(atlas)

    asyncio.run(run())


@pytest.fixture
def remade(monkeypatch: pytest.MonkeyPatch) -> list[TradingRelease]:
    """``rebuilt()`` that hands out a new strategy, and the releases it made."""
    made: list[TradingRelease] = []

    def rebuild(item: TradingRelease) -> TradingRelease:
        new = TradingRelease(release=item.release, strategy=SimpleNamespace(), no_entries=item.no_entries)  # type: ignore[arg-type]
        made.append(new)
        return new

    monkeypatch.setattr(module, "rebuilt", rebuild)
    return made


# ── Pause ────────────────────────────────────────────────────────────────


def test_pause_stops_new_positions_and_cancels_entries(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        text = await atlas.control.pause("trend")
        assert text == "'trend' is paused. It opens nothing. Its stop-loss, target and closing rule go on"
        assert atlas.record() == ("paused", "paused by the operator")
        assert atlas.execution.withdrawn == ["trend"]
        assert atlas.runner.running == {"trend"}, "it goes on closing what it holds"
        assert atlas.runner.dropped == []

    _with(tmp_path, body)


def test_pause_twice_changes_nothing(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        first = await atlas.control.pause("trend")
        since = atlas.state.strategy_records()["trend"].since
        assert await atlas.control.pause("trend") == first
        assert atlas.state.strategy_records()["trend"].since == since
        assert atlas.execution.withdrawn == ["trend", "trend"], "an entry may be left from the first time"

    _with(tmp_path, body)


def test_a_pause_of_the_shutdown_becomes_one_of_the_operator(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.state.transition_state("trend", "paused", reason=SHUTDOWN_PAUSE_REASON)
        await atlas.control.pause("trend")
        assert atlas.record() == ("paused", "paused by the operator")
        assert atlas.state.activate_strategy("trend")
        assert atlas.record() == ("paused", "paused by the operator"), "the next start does not end it"

    _with(tmp_path, body)


@pytest.mark.parametrize(("times", "state"), [(1, "isolated"), (3, "disabled")])
def test_pause_keeps_one_stopped_after_errors_so(tmp_path: Path, times: int, state: str) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors(times)
        before = atlas.record()
        text = await atlas.control.pause("trend")
        assert "is stopped after errors already" in text
        assert atlas.record() == before
        assert before[0] == state

    _with(tmp_path, body)


def test_pause_names_the_entries_that_may_still_fill(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.execution.unconfirmed = ["AAPL", "MSFT"]
        text = await atlas.control.pause("trend")
        assert "entry orders in AAPL, MSFT are cancelled" in text
        assert "Check them in TWS" in text
        assert atlas.record()[0] == "paused"

    _with(tmp_path, body)


def test_one_that_never_started_cannot_be_paused(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        with pytest.raises(CommandRefusedError, match="did not start"):
            await atlas.control.pause("trend")
        assert atlas.execution.withdrawn == []

    _with(tmp_path, body)


# ── Resume ───────────────────────────────────────────────────────────────


def test_resume_a_paused_one(tmp_path: Path, remade: list[TradingRelease]) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        await atlas.control.pause("trend")
        atlas.connection.connected = False  # it runs already, so this does not matter
        assert await atlas.control.resume("trend") == "'trend' is active. It acts at its next run"
        assert atlas.record() == ("active", "operator_resume")
        assert atlas.runner.started == []
        assert remade == [], "a paused one is not made anew"
        assert atlas.execution.restored == 0

    _with(tmp_path, body)


def test_resume_an_active_one_does_nothing(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        since = atlas.state.strategy_records()["trend"].since
        assert await atlas.control.resume("trend") == "'trend' is active already"
        assert atlas.state.strategy_records()["trend"].since == since
        assert atlas.runner.started == []

    _with(tmp_path, body)


def test_resume_starts_one_stopped_after_errors_made_anew(tmp_path: Path, remade: list[TradingRelease]) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors()
        old = atlas.releases.trading["trend"]
        assert await atlas.control.resume("trend") == "'trend' is active. It acts at its next run"
        assert atlas.runner.started == ["trend"]
        assert atlas.releases.trading["trend"] is remade[0]
        assert remade[0].strategy is not old.strategy
        assert atlas.record()[0] == "active"
        assert atlas.idle.started == [], "only where it runs"

    _with(tmp_path, body)


def test_the_third_stop_needs_the_cause_to_be_solved(tmp_path: Path, remade: list[TradingRelease]) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors(3)
        with pytest.raises(CommandRefusedError, match="confirm that the cause is solved"):
            await atlas.control.resume("trend")
        assert atlas.record()[0] == "disabled"
        assert atlas.runner.started == []
        await atlas.control.resume("trend", cause_solved=True)
        assert atlas.record()[0] == "active"
        assert atlas.runner.started == ["trend"]

    _with(tmp_path, body)


def test_a_strategy_that_cannot_be_made_anew_stays_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_item: TradingRelease) -> TradingRelease:
        raise ValueError("bad code")

    monkeypatch.setattr(module, "rebuilt", broken)

    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors()
        with pytest.raises(CommandRefusedError, match="cannot start: ValueError: bad code"):
            await atlas.control.resume("trend")
        assert atlas.record()[0] == "isolated"
        assert atlas.runner.started == []

    _with(tmp_path, body)


def test_resume_says_if_the_strategy_did_not_start(tmp_path: Path, remade: list[TradingRelease]) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors()
        atlas.runner.starts = False
        text = await atlas.control.resume("trend")
        assert "could not be started now" in text
        assert atlas.record()[0] == "active", "it is tried again at the next start"

    _with(tmp_path, body)


def test_resume_does_not_wait_for_ever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remade: list[TradingRelease], caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(module, "_START_TIMEOUT_SECONDS", 0.01)

    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors()
        atlas.runner.hangs = True
        assert "could not be started now" in await asyncio.wait_for(atlas.control.resume("trend"), 2)
        assert "did not start" in caplog.text

    _with(tmp_path, body)


def test_a_strategy_does_not_start_without_a_connection(tmp_path: Path, remade: list[TradingRelease]) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors()
        atlas.connection.connected = False
        with pytest.raises(CommandRefusedError, match="only start while Atlas is connected"):
            await atlas.control.resume("trend")
        assert atlas.record()[0] == "isolated"
        assert remade == []

    _with(tmp_path, body)


def test_a_position_without_a_stop_is_checked_again(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.state.transition_state("trend", "paused", reason="position_without_stop")
        atlas.execution.on_restore = lambda: atlas.state.transition_state(
            "trend", "paused", reason="position_without_stop"
        )
        with pytest.raises(CommandRefusedError, match="stays paused: it holds a position without a stop-loss"):
            await atlas.control.resume("trend")
        assert atlas.record() == ("paused", "position_without_stop")
        atlas.execution.on_restore = None  # now it has its stop
        assert "is active" in await atlas.control.resume("trend")
        assert atlas.execution.restored == 2

    _with(tmp_path, body)


@pytest.mark.parametrize(
    ("no_entries", "halted", "added"),
    [
        ("it failed a check", False, ". It still opens no positions: it failed a check"),
        (None, True, ". Nothing opens today, because the daily loss limit was reached"),
        ("it failed a check", True, ". It still opens no positions: it failed a check"),
    ],
)
def test_resume_says_why_nothing_may_open(tmp_path: Path, no_entries: str | None, halted: bool, added: str) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        await atlas.control.pause("trend")
        atlas.breaker.is_halted = halted
        assert await atlas.control.resume("trend") == f"'trend' is active. It acts at its next run{added}"

    _with(tmp_path, body, trading={"trend": _release("trend", no_entries=no_entries)})


def test_one_that_was_refused_cannot_be_resumed(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        with pytest.raises(CommandRefusedError, match="'broken' cannot trade: the release is damaged"):
            await atlas.control.resume("broken")

    _with(tmp_path, body, refused={"broken": "the release is damaged"})


def test_one_that_left_the_portfolio_cannot_be_resumed(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.state.activate_strategy("old")
        atlas.state.transition_state("old", "paused", reason="x")
        with pytest.raises(CommandRefusedError, match="it is not in the portfolio of this account"):
            await atlas.control.resume("old")
        assert atlas.record("old")[0] == "paused"

    _with(tmp_path, body)


# ── Remove ───────────────────────────────────────────────────────────────


def test_remove_is_refused_while_it_holds_something(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.hold()
        with pytest.raises(CommandRefusedError, match="still holds 100 AAPL"):
            await atlas.control.remove("trend")
        assert atlas.record()[0] == "active"
        assert atlas.execution.withdrawn == []
        assert atlas.runner.dropped == atlas.idle.dropped == []

    _with(tmp_path, body)


def test_remove_is_refused_while_an_order_is_left(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.execution.orders = [_order("trend", "MSFT")]
        with pytest.raises(CommandRefusedError, match="is paused, but it has an order in MSFT at IBKR"):
            await atlas.control.remove("trend")
        assert atlas.record() == ("paused", "removed by the operator")
        assert atlas.runner.dropped == []
        assert atlas.runner.running == {"trend"}

    _with(tmp_path, body)


def test_remove_is_refused_if_an_entry_fills_while_it_is_cancelled(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.execution.on_withdraw = lambda: atlas.hold(quantity="3")
        with pytest.raises(CommandRefusedError, match="is paused, but it holds 3 AAPL"):
            await atlas.control.remove("trend")
        assert atlas.runner.dropped == []

    _with(tmp_path, body)


def test_a_removed_one_no_longer_runs_and_resume_brings_it_back(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.hold()
        atlas.hold(quantity="-100")  # closed again
        assert await atlas.control.remove("trend") == "'trend' no longer runs. It holds nothing and has no orders"
        assert atlas.record() == ("paused", "removed by the operator")
        assert atlas.runner.dropped == atlas.idle.dropped == ["trend"]
        assert atlas.runner.running == set()
        assert atlas.execution.withdrawn == ["trend"]
        assert "is active" in await atlas.control.resume("trend")
        assert atlas.runner.started == ["trend"]
        assert atlas.runner.running == {"trend"}

    _with(tmp_path, body)


def test_one_that_never_started_is_removed_too(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        await atlas.control.remove("trend")
        assert atlas.runner.dropped == ["trend"]
        assert atlas.state.strategy_records() == {}

    _with(tmp_path, body)


# ── Stop ─────────────────────────────────────────────────────────────────


def test_stop_uses_the_orderly_shutdown(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        assert await atlas.control.stop() == "Trading stops. Stops and targets stay at IBKR"
        assert atlas.shutdown.calls == [("full", "operator", "the operator stopped it")]
        assert await atlas.control.stop() == "Trading is stopping already"
        assert len(atlas.shutdown.calls) == 1

    _with(tmp_path, body)


def test_stop_is_refused_while_the_kill_switch_closes(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.execution.is_killed = True
        with pytest.raises(CommandRefusedError, match="kill switch"):
            await atlas.control.stop()
        assert atlas.shutdown.calls == []

    _with(tmp_path, body)


# ── What is refused ──────────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["pause", "resume", "remove"])
@pytest.mark.parametrize(
    ("condition", "message"),
    [
        ("killed", "kill switch has fired"),
        ("stopping", "Atlas is stopping"),
        ("not ready", "still starting its strategies"),
    ],
)
def test_nothing_changes_when_atlas_cannot_take_commands(
    tmp_path: Path, command: str, condition: str, message: str
) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.execution.is_killed = condition == "killed"
        atlas.shutdown.shutdown_in_progress = condition == "stopping"
        atlas.runner.ready = condition != "not ready"
        with pytest.raises(CommandRefusedError, match=message):
            await getattr(atlas.control, command)("trend")
        assert atlas.record()[0] == "active"
        assert atlas.execution.withdrawn == []
        assert atlas.runner.dropped == atlas.runner.started == []

    _with(tmp_path, body)


@pytest.mark.parametrize("command", ["pause", "resume", "remove"])
def test_an_unknown_name(tmp_path: Path, command: str) -> None:
    async def body(atlas: _Atlas) -> None:
        with pytest.raises(UnknownStrategyError, match="no strategy 'nobody'"):
            await getattr(atlas.control, command)("nobody")

    _with(tmp_path, body)


def test_commands_run_one_at_a_time(tmp_path: Path, remade: list[TradingRelease]) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors()
        release = asyncio.Event()
        original = atlas.runner.start

        async def slow(name: str) -> bool:
            await release.wait()
            return await original(name)

        atlas.runner.start = slow  # type: ignore[method-assign]
        resuming = asyncio.create_task(atlas.control.resume("trend"))
        pausing = asyncio.create_task(atlas.control.pause("trend"))
        await asyncio.sleep(0.05)
        assert not pausing.done()
        assert atlas.execution.withdrawn == []
        release.set()
        await asyncio.wait_for(asyncio.gather(resuming, pausing), 2)
        assert atlas.record() == ("paused", "paused by the operator")

    _with(tmp_path, body)


# ── State ────────────────────────────────────────────────────────────────


def test_the_state_of_the_process(tmp_path: Path) -> None:
    listings = {"VUAG": {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}}
    config = SystemConfig.model_validate({"execution": {"listings": listings}})
    later, sooner = _NOW + timedelta(days=1), _NOW + timedelta(hours=1)
    trading = {"zed": _release("zed", "AAPL"), "abc": _release("abc", "VUAG", kind="universe", no_entries="why")}

    async def body(atlas: _Atlas) -> None:
        state = atlas.control.state()
        assert (state.mode, state.pid, state.status, state.halted_today) == ("paper", os.getpid(), "running", False)
        assert state.connection.connected
        assert state.busy_until is None or state.busy_until > _NOW
        assert [(run.city, run.at) for run in state.next_runs] == [(LONDON.city, sooner), (US.city, later)]
        atlas.breaker.is_halted = True
        atlas.shutdown.shutdown_in_progress = True
        state = atlas.control.state()
        assert (state.status, state.halted_today) == ("stopping", True)
        atlas.execution.is_killed = True
        assert atlas.control.state().status == "kill switch"

    _with(
        tmp_path,
        body,
        config=config,
        trading=trading,
        schedules=[_Schedule(US, later), _Schedule(LONDON, sooner)],
    )


def test_only_markets_in_which_something_trades_have_a_next_run(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        assert [run.city for run in atlas.control.state().next_runs] == [US.city]

    _with(tmp_path, body, schedules=[_Schedule(US, _NOW), _Schedule(LONDON, _NOW)])


def test_the_next_run_in_words(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        assert atlas.control.next_run_in_words(_NOW) == "in New York on 29 December at 09:00 local time"

    _with(tmp_path, body, schedules=[_Schedule(US, datetime(2026, 12, 29, 14, tzinfo=UTC))])


def test_there_is_no_next_run_if_nothing_trades(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        assert atlas.control.next_run_in_words(_NOW) is None

    _with(tmp_path, body, trading={}, schedules=[_Schedule(US, _NOW)])


def test_strategies_in_the_order_of_the_portfolio_then_refused_then_leftovers(tmp_path: Path) -> None:
    trading = {"zed": _release("zed", "AAPL", "MSFT", kind="universe"), "abc": _release("abc")}

    async def body(atlas: _Atlas) -> None:
        atlas.start("zed")
        atlas.hold("zed", "AAPL", "1000")
        atlas.hold("zed", "MSFT", "5")
        atlas.hold("zed", "MSFT", "-5")  # flat again, so not a position
        atlas.hold("leftover", "KO", "7")
        atlas.prices.update("AAPL", 101.25, _NOW)
        atlas.hold("gone", "PEP", "1")
        atlas.hold("gone", "PEP", "-1")  # holds nothing any more
        atlas.execution.orders = [
            _order("zed"),
            _order("zed", parent=1, order_type="STP"),
            _order("zed", parent=1),
            _order("ordering"),
            _order("protected", parent=1),
        ]
        strategies = atlas.control.state().strategies
        assert [item.name for item in strategies] == ["zed", "abc", "broken", "leftover", "ordering"]
        zed, abc, broken, leftover, ordering = strategies
        assert (zed.state, zed.running, zed.kind, zed.release_id) == ("active", True, "universe", "id-zed")
        assert zed.symbols == ["AAPL", "MSFT"]
        assert zed.working_orders == 1, "stops and targets are not counted"
        assert [(p.symbol, p.quantity, p.avg_entry_price, p.currency) for p in zed.positions] == [
            ("AAPL", "1000", "100.50", "USD")
        ]
        assert (abc.state, abc.running, abc.since, abc.reason) == ("not_started", False, None, None)
        assert (broken.state, broken.reason, broken.release_id, broken.symbols) == ("refused", "damaged", None, [])
        assert leftover.state == "refused"
        assert leftover.reason == "it is not in the portfolio of this account"
        assert [p.quantity for p in leftover.positions] == ["7"]
        assert [p.last_price for p in zed.positions + leftover.positions] == ["101.25", None]
        assert (ordering.positions, ordering.working_orders) == ([], 1)

    _with(tmp_path, body, trading=trading, refused={"broken": "damaged"})


def test_the_status_of_a_strategy_stopped_after_errors(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.stop_after_errors(3)
        (item,) = atlas.control.state().strategies
        assert (item.state, item.times_stopped, item.needs_confirmation) == ("disabled", 3, True)
        assert item.since is not None
        assert not item.running

    _with(tmp_path, body)


# ── Positions that differed from IBKR ────────────────────────────────────


def _differs(atlas: _Atlas, broker: str, *, symbol: str = "AAPL", held: str = "100") -> None:
    """IBKR holds *broker* and reports no execution, so the price is an estimate."""
    difference = Difference(symbol=symbol, currency="USD", atlas=Decimal(held), broker=Decimal(broker))
    atlas.changes.take_over([difference], [], "running")


def test_the_price_of_a_trade_counts_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # where the incident files go

    async def body(atlas: _Atlas) -> None:
        atlas.start()
        atlas.hold()
        atlas.state.persist_position(atlas.execution.ledger.get_position("trend", "AAPL"))
        atlas.state.get_connection().execute(
            "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
            "gbp_rate, usd_rate) VALUES ('trend', 'AAPL', ?, 'BUY', 100, 100.5, 1, 0.8, 1)",
            (_NOW.isoformat(),),
        )
        atlas.state.get_connection().commit()
        _differs(atlas, "60")
        atlas.prices.update("AAPL", 120.5, _NOW)

        text = await atlas.control.enter_price(2, Decimal("110.5"))

        assert text == "Trade 2 of trend in AAPL now counts with a price of 110.5"
        position = atlas.execution.ledger.get_position("trend", "AAPL")
        assert (position.quantity, position.realized_pnl, position.unrealized_pnl) == (60, 400, 1200)
        with pytest.raises(CommandRefusedError, match="known already"):
            await atlas.control.enter_price(2, Decimal(1))

    _with(tmp_path, body)


def test_a_price_for_a_trade_that_does_not_exist_is_refused(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        with pytest.raises(CommandRefusedError, match="trade 9 does not exist"):
            await atlas.control.enter_price(9, Decimal(1))

    _with(tmp_path, body)


def test_what_belongs_to_no_strategy_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # where the incident files go

    async def body(atlas: _Atlas) -> None:
        _differs(atlas, "30", symbol="MSFT", held="0")
        statuses = {status.name: status for status in atlas.control.state().strategies}
        orphan = statuses["orphan"]
        assert (orphan.state, orphan.running) == ("no_strategy", False)
        assert orphan.reason == "IBKR holds this, but no strategy of Atlas bought it"
        assert [(position.symbol, position.quantity) for position in orphan.positions] == [("MSFT", "30")]

    _with(tmp_path, body)


def test_the_state_tells_the_last_check_and_the_last_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # where the incident files go

    async def body(atlas: _Atlas) -> None:
        state = atlas.control.state()
        assert (state.last_check, state.last_difference) == (None, None)
        atlas.start()
        _differs(atlas, "30", symbol="MSFT", held="0")
        first = atlas.control.state()
        assert first.last_check == first.last_difference
        atlas.changes.record("running", "agreed")
        later = atlas.control.state()
        assert later.last_check is not None
        assert later.last_check.result == "agreed"
        assert later.last_difference == first.last_difference

    _with(tmp_path, body)


# ── The account at IBKR ──────────────────────────────────────────────────


def test_the_state_says_what_ibkr_says_about_the_account(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        assert atlas.control.state().account is None, "IBKR has not sent anything yet"
        book = atlas.prices
        book.cash = {"USD": Decimal("-250.50"), "GBP": Decimal(1000)}
        book.margin = {"ExcessLiquidity": Decimal("1E+4"), "InitMarginReq": Decimal("12.5")}
        book.account_values_at = _NOW
        assert atlas.control.state().account is None, "the main figure is missing"

        book.broker_net_liquidation, book.account_currency = Decimal("100000.25"), "GBP"
        account = atlas.control.state().account
        assert account is not None
        assert (account.at, account.currency, account.net_liquidation) == (_NOW, "GBP", "100000.25")
        assert account.cash == {"GBP": "1000", "USD": "-250.50"}
        assert (account.excess_liquidity, account.initial_margin) == ("10000", "12.5")
        assert (account.available_funds, account.maintenance_margin) == (None, None)

    _with(tmp_path, body)
