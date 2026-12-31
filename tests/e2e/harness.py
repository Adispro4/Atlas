"""Runs the real ``live._run_gateway``, against a ``SimBroker`` with a controlled clock or against paper TWS.

One ``Harness`` is one trading PC: a working folder with its databases, a broker
and a clock. ``run()`` is one Atlas process. Call it again to restart Atlas.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import gc
import shutil
import socket
import sqlite3
import textwrap
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import live
import yaml
from ibapi.order import Order

from src.core import waiting
from src.core.config import load_and_validate_config
from src.core.portfolio import LIMITS, with_portfolio
from src.core.releases import (
    Release,
    ReleaseError,
    ReleaseStore,
    TestedForm,
    brackets_of,
    shared_code_hash,
    trade_settings,
)
from src.execution.orchestration import broker_requests, drift_check, schedule
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import DailyCircuitBreaker
from src.execution.positions import position_monitor
from src.execution.shutdown import ShutdownManager
from src.execution.state.reconciliation import BootReconciler
from src.strategy.parameters import build_strategy
from src.strategy.validation_gate import load_strategy_source
from tests.e2e.sim_broker import ET, SimBroker


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from zoneinfo import ZoneInfo

    import pytest
    import time_machine

    from src.core.config import SystemConfig
    from src.core.drift import Expected
    from src.execution.orders.execution import OrderResult
    from src.gateway.gateway import IBKRGateway
    from src.strategy.models import PositionView

REPO_CONFIG = "config/config.yaml"
AMOUNTS = {
    "initial_equity": 100_000,
    "daily_loss_limit": 10_000,
    "max_position_size": 50_000,
    "per_strategy_max_notional": 25_000,
}
"""Round numbers that the tests calculate with. They do not follow the amounts in the operator's config."""

_STRATEGY = '''
"""Test strategy. The harness supplies its signals."""

from pydantic import BaseModel

from src.strategy.base import BaseStrategy


class Scripted(BaseStrategy):
    class Parameters(BaseModel):
        unused: int = 1

    @property
    def name(self):
        return "{name}"

    @property
    def timeframe(self):
        return "{timeframe}"

    @property
    def min_warmup_bars(self):
        return 1

    def generate_signals(self, data):
        raise AssertionError("no plan given for {name}")

    def on_fill(self, fill_event):
        pass
'''

_UNIVERSE_STRATEGY = '''
"""Test universe strategy. The harness supplies its targets."""

from pydantic import BaseModel

from src.strategy.base_universe import BaseUniverseStrategy


class Scripted(BaseUniverseStrategy):
    class Parameters(BaseModel):
        unused: int = 1

    @property
    def name(self):
        return "{name}"

    @property
    def universe_symbols(self):
        return {symbols!r}

    @property
    def rebalance_frequency(self):
        return "{frequency}"

    @property
    def min_warmup_bars(self):
        return 1

    def generate_portfolio(self, universe_data):
        raise AssertionError("no plan given for {name}")

    def on_fill(self, fill_event):
        pass
'''


@dataclass(frozen=True)
class _Tested:
    """A strategy of the test, from which the harness makes a release."""

    source: str
    symbols: list[str]
    schedule: str
    universe: bool = False


class Atlas:
    """A running Atlas process, as seen by a test script."""

    def __init__(self) -> None:
        self.shutdown_manager: ShutdownManager | None = None
        self.execution_manager: ExecutionManager | None = None
        self.daily_breaker: DailyCircuitBreaker | None = None

    @property
    def gateway(self) -> IBKRGateway:
        assert self.shutdown_manager is not None
        return self.shutdown_manager._gateway

    @property
    def kill_switch_event(self) -> asyncio.Event:
        assert self.shutdown_manager is not None
        return self.shutdown_manager._kill_switch_event

    async def until(self, condition: Callable[[], Any], what: str, timeout: float = 10.0) -> Any:
        """Wait for *condition*, failing with *what* if it does not happen."""
        deadline = asyncio.get_running_loop().time() + timeout
        while not (result := condition()):
            if asyncio.get_running_loop().time() > deadline:
                msg = f"timed out waiting for: {what}"
                raise AssertionError(msg)
            await asyncio.sleep(0.02)
        return result

    async def started(self) -> None:
        """Wait until boot has finished and the background tasks are running."""
        await self.until(lambda: self.shutdown_manager, "startup to finish", timeout=20)
        await asyncio.sleep(0.1)

    async def settle(self, seconds: float = 0.3) -> None:
        """Let queued broker events be handled."""
        await asyncio.sleep(seconds)

    async def stop(self) -> None:
        """Shut down the way the operator does."""
        assert self.shutdown_manager is not None
        await self.shutdown_manager.initiate("full")

    async def place(self, broker: SimBroker, action: str, quantity: int, symbol: str, price: float) -> int:
        """Record a limit order the way ``submit_signal`` does, then send it."""
        manager = self.execution_manager
        assert manager is not None
        (order_id,) = manager._order_id_dispenser.allocate(1)
        now = datetime.now(UTC).isoformat()
        conn = manager._get_audit_conn()
        conn.execute(
            "INSERT INTO order_audit (order_id, strategy_name, symbol, action, order_type, quantity, limit_price, "
            "status, remaining_qty, parent_id, timeframe, created_at, last_updated_at) "
            "VALUES (?, 'trend', ?, ?, 'LMT', ?, ?, 'SUBMITTED', ?, 0, '1 day', ?, ?)",
            (order_id, symbol, action, quantity, price, quantity, now, now),
        )
        conn.commit()
        order = Order()
        order.action, order.orderType, order.totalQuantity, order.lmtPrice = action, "LMT", quantity, price
        order.tif, order.transmit = "DAY", True
        await self.gateway.place_order(order_id, broker.contract(symbol), order)
        return order_id

    async def place_buy(self, broker: SimBroker) -> int:
        """Send a buy order for 10 AAPL at 100."""
        return await self.place(broker, "BUY", 10, "AAPL", 100.0)

    async def want(
        self,
        target: float,
        symbol: str = "AAPL",
        *,
        last: float = 100.0,
        stop: float = 90.0,
        goal: float = 120.0,
        price: float | None = None,
        level: float | None = None,
        strategy: str = "trend",
        **options: Any,
    ) -> OrderResult:
        """Ask for a signed position the way the dispatcher does for *strategy*.

        The test needs a strategy of that name, see ``Workspace.allow_orders()``.
        """
        manager = self.execution_manager
        assert manager is not None
        await self.until(lambda: manager.is_strategy_registered(strategy), f"strategy {strategy} to start")
        return await manager.submit_signal(
            strategy_name=strategy,
            signal=signal(target, stop=stop, goal=goal, price=price, level=level),
            contract=manager.contract(symbol),
            last_price=last,
            bar_close_time=datetime.now(UTC),
            timeframe="1 day",
            **options,
        )

    async def equity(self) -> float:
        """Account equity as the risk checks see it."""
        assert self.shutdown_manager is not None
        return float(await self.shutdown_manager._equity_provider.get_equity())

    def held(self, strategy: str, symbol: str) -> float:
        """Position in Atlas's own ledger."""
        assert self.execution_manager is not None
        return float(self.execution_manager.ledger.get_position(strategy, symbol).quantity)


class _CrashError(BaseException):
    """Ends the process without giving Atlas a chance to clean up."""


class Workspace:
    """A working folder in which Atlas can run, with the broker that the config names."""

    def __init__(
        self,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        repo_root: Path,
    ) -> None:
        self.folder = folder
        self.plans: dict[str, Callable[..., dict[str, Any]]] = {}
        self._tested: dict[str, _Tested] = {}
        self.closing_rules: dict[str, Callable[[Any, PositionView], str | None]] = {}
        self.atlas = Atlas()
        self.expected: Expected | None = None
        """What the drift check of every new release compares with."""
        self.notifier: Any = None
        """Is told what the operator would be told."""
        shipped = yaml.safe_load((repo_root / REPO_CONFIG).read_text(encoding="utf-8"))
        shipped["storage"]["portfolio_file"] = str(repo_root / shipped["storage"]["portfolio_file"])
        self.config: dict[str, Any] = with_portfolio(shipped)
        del self.config["storage"]["portfolio_file"]
        self.portfolio_apart = False
        """Whether ``write_config()`` puts the strategies and limits into a portfolio file."""
        self.config["storage"]["historical_data_path"] = str(folder / "historical")
        self.config["capital"]["strategy_weights"] = {}
        self.config["risk"] |= AMOUNTS
        self.config.setdefault("monitoring", {})
        (folder / "src/strategy/implementations").mkdir(parents=True, exist_ok=True)
        self._capture(monkeypatch)

    # ── Setting up ───────────────────────────────────────────────────────

    def add_strategy(
        self,
        name: str,
        plan: Callable[[Any], dict[str, Any]],
        *,
        symbol: str = "AAPL",
        schedule: str = "daily",
        weight: float = 1.0,
        timeframe: str = "1 day",
        closes: Callable[[Any, PositionView], str | None] | None = None,
    ) -> None:
        """Add a single-symbol strategy whose ``generate_signals`` is *plan*, and *closes* its closing rule."""
        self._add(name, _Tested(_STRATEGY.format(name=name, timeframe=timeframe), [symbol], schedule), plan, weight)
        if closes is not None:
            self.closing_rules[name] = closes

    def add_universe_strategy(
        self,
        name: str,
        symbols: list[str],
        plan: Callable[[Any], dict[str, Any]],
        *,
        frequency: str = "daily",
        weight: float = 1.0,
    ) -> None:
        """Add a universe strategy whose ``generate_portfolio`` is *plan*."""
        source = _UNIVERSE_STRATEGY.format(name=name, symbols=symbols, frequency=frequency)
        self._add(name, _Tested(source, symbols, frequency, universe=True), plan, weight)

    def allow_orders(self, name: str = "trend", weight: float = 1.0) -> None:
        """Add a strategy that does not run this week, so that a test can send orders in its name."""
        self.add_strategy(name, lambda _data: signal(0, side=0, stop=1, goal=1), schedule="weekly", weight=weight)

    def _add(self, name: str, tested: _Tested, plan: Callable[..., dict[str, Any]], weight: float) -> None:
        path = self.folder / "src/strategy/implementations" / f"{name}.py"
        path.write_text(textwrap.dedent(tested.source), encoding="utf-8")
        self.config["execution"].setdefault("strategies", []).append(name)
        self.config["capital"]["strategy_weights"][name] = weight
        self.plans[name] = plan
        self._tested[name] = tested

    def write_config(self) -> tuple[SystemConfig, Path]:
        """Write and load the configuration as it is now."""
        path, config = self.folder / "config.yaml", copy.deepcopy(self.config)
        if self.portfolio_apart:
            weights = config["capital"].pop("strategy_weights")
            names = config["execution"].pop("strategies")
            rules = config["drift"].pop("strategies", {})
            portfolio = {
                "strategies": {name: {"weight": weights[name], **rules.get(name, {})} for name in names},
                "risk": {limit: config["risk"].pop(limit) for limit in LIMITS if limit in config["risk"]},
            }
            config["storage"]["portfolio_file"] = str(self.folder / "portfolio.yaml")
            text = yaml.safe_dump(portfolio, sort_keys=False)
            (self.folder / "portfolio.yaml").write_text(text, encoding="utf-8")
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        return load_and_validate_config(path), path

    def releases(self) -> ReleaseStore:
        """The release database. Every strategy without a release gets one, tested with the settings of now."""
        config, _path = self.write_config()
        store = ReleaseStore(Path(config.storage.strategy_registry_db))
        for name, tested in self._tested.items():
            try:
                store.get_id(name)
            except ReleaseError:
                store.add(replace(_release(name, tested, config), expected=self.expected))
                if config.ibkr.trading_mode == "live":
                    ReleaseStore.of(config).go_live(store.get(name), [], None)
        return store

    def change_code(self, name: str, old: str, new: str, **form_values: Any) -> None:
        """Replace the release of *name* by one with other code, and other *form_values*."""
        store = self.releases()
        release = store.get(name)
        assert old in release.form.source
        source = release.form.source.replace(old, new)
        form = replace(release.form, source=source, code_hash=shared_code_hash(source), **form_values)
        store.add(replace(release, release_id=f"{release.release_id}-changed", form=form))

    # ── Running ──────────────────────────────────────────────────────────

    def run(self, script: Callable[[Atlas], Awaitable[None]], *, timeout: float = 20.0) -> int:
        """Run one Atlas process while *script* drives it. Returns the exit code."""
        self.config["monitoring"]["api_port"] = _free_port()  # a crashed process may still hold the last one
        self.releases()
        config, path = self.write_config()
        self.atlas = Atlas()

        async def process() -> None:
            atlas_task = asyncio.create_task(live._run_gateway(config, path, self.notifier))
            script_task = asyncio.create_task(script(self.atlas))  # type: ignore[arg-type]
            both = {atlas_task, script_task}
            done, _ = await asyncio.wait(both, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if script_task in done:
                await script_task  # raises the script's failure
            elif atlas_task in done and atlas_task.exception() is not None:
                script_task.cancel()
                await atlas_task  # raises the failure of Atlas
            done, pending = await asyncio.wait(both, timeout=timeout)
            if pending:
                raise AssertionError("still running: " + _describe_tasks())
            for task in done:
                await task

        try:
            asyncio.run(process())
        except SystemExit as exc:
            return int(exc.code or 0)
        except _CrashError:
            self._restore_after_crash()
            return -1
        return 0

    def _restore_after_crash(self) -> None:
        _close_databases(self.folder / "data")
        shutil.rmtree(self.folder / "data")
        (self.folder / "data_at_crash").rename(self.folder / "data")

    def _capture(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep references to the objects ``_run_gateway`` builds, and plug in the plans."""
        original_shutdown = ShutdownManager.__init__
        original_execution = ExecutionManager.__init__
        original_breaker = DailyCircuitBreaker.__init__
        original_register = ExecutionManager.register_strategy

        def shutdown_init(instance: ShutdownManager, *args: Any, **kwargs: Any) -> None:
            original_shutdown(instance, *args, **kwargs)
            self.atlas.shutdown_manager = instance

        def execution_init(instance: ExecutionManager, *args: Any, **kwargs: Any) -> None:
            original_execution(instance, *args, **kwargs)
            self.atlas.execution_manager = instance

        def breaker_init(instance: DailyCircuitBreaker, *args: Any, **kwargs: Any) -> None:
            original_breaker(instance, *args, **kwargs)
            self.atlas.daily_breaker = instance

        def register(instance: ExecutionManager, name: str, strategy: Any) -> None:
            method = "generate_portfolio" if hasattr(strategy, "generate_portfolio") else "generate_signals"
            if name in self.plans:  # else its own code decides
                setattr(strategy, method, self.plans[name])
            if (closes := self.closing_rules.get(name)) is not None:
                strategy.exit_reason = lambda data: closes(data, strategy.position)
            original_register(instance, name, strategy)

        monkeypatch.setattr(ShutdownManager, "__init__", shutdown_init)
        monkeypatch.setattr(ShutdownManager, "register_signal_handlers", lambda _self, _loop: None)
        monkeypatch.setattr(ExecutionManager, "__init__", execution_init)
        monkeypatch.setattr(DailyCircuitBreaker, "__init__", breaker_init)
        monkeypatch.setattr(ExecutionManager, "register_strategy", register)

    # ── What tests assert on ─────────────────────────────────────────────

    def rows(self, database: str, query: str, *args: Any) -> list[tuple[Any, ...]]:
        """Query ``live_state`` or ``audit``."""
        connection = sqlite3.connect(self.folder / "data" / f"{database}.sqlite")
        try:
            return connection.execute(query, args).fetchall()
        finally:
            connection.close()


def hurry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the waits that the real IBKR needs."""
    # The test moves the clock, so look at it often. The simulated broker has no request limit.
    monkeypatch.setattr(waiting, "MAX_NAP_SECONDS", 0.05)
    monkeypatch.setattr(broker_requests, "HISTORY_PACING_SECONDS", 0.0)
    monkeypatch.setattr(schedule, "RETRY_SECONDS", 0.2)
    monkeypatch.setattr(drift_check, "RETRY_SECONDS", 0.2)

    # Nothing arrives late from the simulated broker, so do not wait for it.
    monkeypatch.setitem(BootReconciler.__init__.__kwdefaults__, "position_grace_period_sec", 0.1)
    monkeypatch.setattr(position_monitor, "SETTLE_SECONDS", 0.1)


def _close_databases(folder: Path) -> None:
    """Close what a crashed Atlas left open in *folder*. Windows deletes no open file."""
    for found in gc.get_objects():
        if isinstance(found, sqlite3.Connection):
            with contextlib.suppress(sqlite3.ProgrammingError):  # closed already, or of another thread
                files = [Path(row[2]) for row in found.execute("PRAGMA database_list") if row[2]]
                if any(file.is_relative_to(folder.resolve()) for file in files):
                    found.close()


class Harness(Workspace):
    """A workspace with a simulated broker and a clock that the test moves."""

    def __init__(
        self,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        clock: time_machine.Coordinates,
        repo_root: Path,
    ) -> None:
        super().__init__(folder, monkeypatch, repo_root)
        self.broker = SimBroker()
        self.broker.install(monkeypatch)
        self._clock = clock
        hurry(monkeypatch)

    def set_time(self, text: str, zone: ZoneInfo = ET) -> None:
        """Move the clock to *text*, an ISO date and time in *zone*, which is New York."""
        self._clock.move_to(datetime.fromisoformat(text).replace(tzinfo=zone).astimezone(UTC))

    def crash(self) -> None:
        """Kill Atlas from a script: files stay exactly as they are now."""
        shutil.copytree(self.folder / "data", self.folder / "data_at_crash")
        for client, _events in list(self.broker._clients.values()):
            self.broker._disconnect(client)
        raise _CrashError

    def assert_consistent(self) -> None:
        """Atlas and the broker agree, and no working order could open an unwanted position."""
        saved: dict[str, float] = {}
        for symbol, quantity in self.rows("live_state", "SELECT symbol, quantity FROM strategy_positions"):
            saved[symbol] = saved.get(symbol, 0.0) + quantity
        for symbol in {*saved, *self.broker.positions}:
            at_broker = self.broker.position(symbol)
            assert saved.get(symbol, 0.0) == at_broker, f"{symbol}: Atlas has {saved.get(symbol)}, broker {at_broker}"
            low, high = self.broker.worst_case_positions(symbol)
            if at_broker >= 0:
                assert low >= 0, f"{symbol}: working orders could sell to {low}"
            if at_broker <= 0:
                assert high <= 0, f"{symbol}: working orders could buy to {high}"


def _release(name: str, tested: _Tested, config: SystemConfig) -> Release:
    source = textwrap.dedent(tested.source)
    kind = "universe" if tested.universe else "single"
    form = TestedForm(
        strategy=name,
        kind=kind,
        source=source,
        parameters=build_strategy(load_strategy_source(source, name)).parameters,
        symbols=tested.symbols,
        extra_symbols=[],
        schedule=tested.schedule,
        settings=trade_settings(config, kind=kind, schedule=tested.schedule, symbols=tested.symbols),
        brackets=brackets_of(config, name) if tested.universe else None,
        code_hash=shared_code_hash(source),
    )
    return Release(f"release-{name}", name, form, run_id="run")


def signal(
    target: float,
    *,
    stop: float,
    goal: float,
    price: float | None = None,
    level: float | None = None,
    side: int | None = None,
) -> dict[str, Any]:
    """A ``generate_signals`` result for a signed *target* position, whose entry waits for *level* if there is one."""
    metadata: dict[str, Any] = {"stop_loss_price": float(stop), "take_profit_price": float(goal)}
    if price is not None:
        metadata["limit_price"] = float(price)
    if level is not None:
        metadata["entry_stop_price"] = float(level)
    direction = side if side is not None else (1 if target > 0 else -1)
    return {
        "signal": direction,
        "confidence": 0.9,
        "target_position_size": float(abs(target)),
        "metadata": metadata,
    }


def _describe_tasks() -> str:
    """Where every unfinished task is waiting, to explain a hang."""
    lines = []
    for task in asyncio.all_tasks():
        frames = task.get_stack(limit=1)
        where = f"{frames[0].f_code.co_filename}:{frames[0].f_lineno}" if frames else "?"
        lines.append(f"{getattr(task.get_coro(), '__qualname__', task)} at {where}")
    return "\n  ".join(["", *sorted(lines)])


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
