# Feature: universe-live-execution-path
# Task 8.17: Unit tests for scheduler lifecycle and activation
"""Unit tests for ``UniverseRebalanceScheduler`` lifecycle and morning runs.

Requirements traced: Req 1.1-1.11, 2.1-2.7.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from src.core.errors import ConfigurationError
from src.core.markets import LONDON, US
from src.execution.orders.execution import VirtualLedger
from src.execution.universe.universe_scheduler import (
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
)
from tests.unit.execution.release_doubles import releases_of
from tests.unit.execution.universe.doubles import DAY, morning_inputs


_US_EASTERN = ZoneInfo("US/Eastern")


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_config(
    *,
    universe_strategies: list[str] | None = None,
    weekly_rebalance_day: int = 0,
) -> MagicMock:
    """Build a mock config."""
    cfg = MagicMock()
    cfg.execution.universe_strategies = universe_strategies or []
    cfg.execution.market_of.return_value = US
    cfg.execution.weekly_rebalance_day = weekly_rebalance_day
    cfg.execution.universe_bracket_overrides = {}
    cfg.execution.min_fresh_data_pct = 90.0
    cfg.backtest.universe_computation_timeout_sec = 10
    cfg.capital.strategy_weights = {}
    return cfg


def _make_context(config: MagicMock | None = None) -> MagicMock:
    ctx = MagicMock()
    ctx.config = config or _make_config()
    counter = {"val": 1000}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    ctx.request_id_dispenser.next = _next
    return ctx


def _make_scheduler(
    config: MagicMock | None = None,
    registry: dict[str, Any] | None = None,
    state_for_strategy: str | None = None,
) -> UniverseRebalanceScheduler:
    ctx = _make_context(config)

    em = MagicMock()
    em.is_strategy_registered = MagicMock(side_effect=lambda n: n in (registry or {}))
    em.register_strategy = MagicMock()
    em.deregister_strategy = MagicMock()

    sp = MagicMock()
    sp.activate_strategy = MagicMock(return_value=state_for_strategy in (None, "active"))
    sp.register_strategy = MagicMock()
    sp.transition_state = MagicMock()
    sp.get_session_state = MagicMock(return_value={"phase": "operational"})

    ca = MagicMock()
    ca.validate_activation = MagicMock()

    return UniverseRebalanceScheduler(
        rates=MagicMock(to_base=MagicMock(return_value=Decimal(1))),
        context=ctx,
        execution_manager=em,
        state_persistence=sp,
        capital_allocator=ca,
        parquet_store=MagicMock(),
        **morning_inputs(),
        kill_switch_event=asyncio.Event(),
        releases={},
    )


def _make_mock_class(name: str = "test_strat") -> type:
    class _MockUniv:
        def __init__(self) -> None:
            self._parameters: dict[str, float] = {}

        @property
        def name(self) -> str:
            return name

        @property
        def universe_symbols(self) -> list[str]:
            return ["AAPL", "MSFT"]

        @property
        def rebalance_frequency(self) -> str:
            return "daily"

        @property
        def min_warmup_bars(self) -> int:
            return 20

        @property
        def bracket_policy(self) -> str:
            return "exempt"

        def generate_portfolio(self, data: Any) -> dict[str, Any]:
            return {"positions": {}, "confidence": 0.5, "metadata": {}}

        def on_fill(self, fill_event: dict[str, object]) -> None:
            pass

    return _MockUniv


def _activate(sched: UniverseRebalanceScheduler, cls: type) -> Any:
    sched._releases = releases_of(cls())
    return sched._activate_strategy("test_strat")


# ── Tests ────────────────────────────────────────────────────────────────────


class TestEmptyUniverseStrategies:
    """Empty config.execution.universe_strategies → scheduler idles."""

    def test_no_strategies(self) -> None:
        cfg = _make_config(universe_strategies=[])
        sched = _make_scheduler(config=cfg)

        shutdown = asyncio.Event()

        async def _run() -> None:
            # Run briefly, then shutdown.
            async def _stopper() -> None:
                await asyncio.sleep(0.1)
                shutdown.set()

            await asyncio.gather(sched.run(shutdown), _stopper())

        asyncio.run(_run())
        # Should exit cleanly without errors.


class TestDisabledStrategySkipped:
    """Strategy with state 'disabled' → skipped with WARNING."""

    def test_disabled_skip(self) -> None:
        sched = _make_scheduler(state_for_strategy="disabled")
        cls = _make_mock_class("test_strat")
        result = _activate(sched, cls)
        assert result is None


class TestPausedStrategySkipped:
    """Strategy with state 'paused' → skipped."""

    def test_paused_skip(self) -> None:
        sched = _make_scheduler(state_for_strategy="paused")
        cls = _make_mock_class("test_strat")
        result = _activate(sched, cls)
        assert result is None


class TestIsolatedStrategySkipped:
    """Strategy with state 'isolated' → skipped."""

    def test_isolated_skip(self) -> None:
        sched = _make_scheduler(state_for_strategy="isolated")
        cls = _make_mock_class("test_strat")
        result = _activate(sched, cls)
        assert result is None


class TestNameCollisionRefused:
    """Name collision → activation refused with ERROR log."""

    def test_collision(self) -> None:
        registry: dict[str, Any] = {"test_strat": MagicMock()}
        sched = _make_scheduler(registry=registry)
        cls = _make_mock_class("test_strat")
        result = _activate(sched, cls)
        assert result is None


class TestMissingCapitalWeight:
    """CapitalAllocator.validate_activation raises → skip."""

    def test_missing_weight(self) -> None:
        sched = _make_scheduler()
        sched._capital_allocator.validate_activation.side_effect = ConfigurationError(
            "No weight configured for 'test_strat'"
        )
        cls = _make_mock_class("test_strat")
        result = _activate(sched, cls)
        assert result is None


class TestValidateActivationRaises:
    """validate_activation raises ConfigurationError → skip."""

    def test_raises(self) -> None:
        sched = _make_scheduler()
        sched._capital_allocator.validate_activation.side_effect = ConfigurationError("fail")
        cls = _make_mock_class("test_strat")
        result = _activate(sched, cls)
        assert result is None


class TestSuccessfulActivation:
    """Successful activation → state transitions, registered in EM."""

    def test_success(self) -> None:
        sched = _make_scheduler()
        cls = _make_mock_class("test_strat")
        result = _activate(sched, cls)
        assert result is not None
        assert result.name == "test_strat"
        assert "test_strat" in sched._active_universe_strategies
        sched._state_persistence.activate_strategy.assert_called_once_with("test_strat")
        sched._execution_manager.register_strategy.assert_called()


class TestMorningRun:
    """Due strategies rebalance one after the other, in config order."""

    def _run(self, states: dict[str, str], due: dict[str, bool], results: dict[str, Any]) -> tuple[list[str], Any]:
        sched = _make_scheduler(config=_make_config(universe_strategies=list(states)))
        for name in reversed(states):
            sched._active_universe_strategies[name] = _ActiveUniverseStrategy(
                instance=MagicMock(),
                name=name,
                universe_symbols=["AAPL"],
                rebalance_frequency=name,  # tells the strategies apart in is_due()
                min_warmup_bars=5,
                bracket_policy="exempt",
                bracket_config=None,
            )
        sched._state_persistence.get_state = states.get
        sched._schedule.is_due = lambda frequency, _day: due[frequency]
        order: list[str] = []

        async def cycle(strategy: _ActiveUniverseStrategy, _day: Any, _shutdown: Any) -> Any:
            order.append(strategy.name)
            return results[strategy.name]

        sched._run_rebalance_cycle = cycle  # type: ignore[method-assign,assignment]
        asyncio.run(sched._run_morning(DAY, asyncio.Event()))
        return order, sched._state_persistence.record_run

    def test_config_order_and_records(self) -> None:
        """A run that failed is not recorded, so a restart on the same morning repeats it."""
        states = dict.fromkeys(["b", "a", "c"], "active")
        order, record = self._run(
            states, dict.fromkeys(states, True), {"b": (True, None), "a": (False, None), "c": (True, None)}
        )
        assert order == ["b", "a", "c"]
        assert [call.args for call in record.call_args_list] == [("b", DAY), ("c", DAY)]

    def test_isolated_and_undue_strategies_do_not_run(self) -> None:
        """A paused one does, because its rebalance may sell. The risk gate refuses its buys."""
        states = {"a": "isolated", "b": "active", "c": "active", "d": "paused"}
        due = {"a": True, "b": False, "c": True, "d": True}
        order, _record = self._run(states, due, {"c": (True, None), "d": (True, None)})
        assert order == ["c", "d"]


# ── Starting and stopping one strategy, on the operator's order ──────────────


def _operated(**kwargs: Any) -> UniverseRebalanceScheduler:
    sched = _make_scheduler(config=_make_config(universe_strategies=["test_strat"]), **kwargs)
    sched._releases = releases_of(_make_mock_class("test_strat")())
    return sched


class TestStartAndDrop:
    """``StrategyRunner`` as the scheduler provides it."""

    def test_serves_its_own_releases_only(self) -> None:
        sched = _operated()
        assert sched.serves("test_strat")
        assert not sched.serves("other")
        sched._market = LONDON
        assert not sched.serves("test_strat"), "it trades in New York"
        sched._market = US
        sched._releases = {}
        assert not sched.serves("test_strat")

    def test_start_and_drop(self) -> None:
        sched = _operated()
        sched._ready = True

        async def _run() -> None:
            assert await sched.start("test_strat") is True
            assert sched.runs("test_strat")
            assert await sched.start("test_strat") is True
            await sched.drop("test_strat")
            await sched.drop("test_strat")

        asyncio.run(_run())
        assert not sched.runs("test_strat")
        sched._execution_manager.register_strategy.assert_called_once()
        sched._execution_manager.deregister_strategy.assert_called_once_with("test_strat")
        sched._state_persistence.transition_state.assert_not_called()

    def test_nothing_starts_before_the_scheduler_is_ready(self) -> None:
        sched = _operated()
        assert sched.ready is False
        assert asyncio.run(sched.start("test_strat")) is False
        sched._execution_manager.register_strategy.assert_not_called()

    def test_one_that_may_not_run_does_not_start(self) -> None:
        sched = _operated(state_for_strategy="disabled")
        sched._ready = True
        assert asyncio.run(sched.start("test_strat")) is False

    @pytest.mark.parametrize("confirmed", [True, False])
    def test_outside_new_york_the_contract_is_confirmed_first(self, confirmed: bool) -> None:
        sched = _operated()
        sched._ready = True
        sched._market = LONDON
        sched._finder.confirm = AsyncMock(return_value=confirmed)
        assert asyncio.run(sched.start("test_strat")) is confirmed
        sched._finder.confirm.assert_awaited_once()

    def test_an_idle_scheduler_runs_a_strategy_that_is_started_later(self) -> None:
        sched = _operated(state_for_strategy="isolated")
        sched._POLL_INTERVAL = 0.01
        sched._schedule.next_run = AsyncMock(side_effect=[DAY, None])
        sched._run_morning = AsyncMock()  # type: ignore[method-assign]
        shutdown = asyncio.Event()

        async def _run() -> None:
            task = asyncio.create_task(sched.run(shutdown))
            await asyncio.sleep(0.05)
            assert sched.ready
            assert not task.done()
            sched._schedule.next_run.assert_not_called()
            sched._state_persistence.activate_strategy.return_value = True
            assert await sched.start("test_strat")
            await asyncio.wait_for(task, 2)

        asyncio.run(_run())
        sched._run_morning.assert_awaited_once_with(DAY, shutdown)
        assert sched.ready is False

    def test_an_idle_scheduler_ends_with_a_shutdown(self) -> None:
        sched = _operated(state_for_strategy="isolated")
        sched._POLL_INTERVAL = 0.01
        shutdown = asyncio.Event()

        async def _run() -> None:
            task = asyncio.create_task(sched.run(shutdown))
            await asyncio.sleep(0.05)
            shutdown.set()
            await asyncio.wait_for(task, 2)

        asyncio.run(_run())
        assert sched.ready is False
        sched._schedule.next_run.assert_not_called()


class TestStoppedAfterErrors:
    """The reason carries the last error, and the alert says so (dashboard plan R97)."""

    def test_reason_and_alert(self) -> None:
        sched = _operated()
        sched._notifier = AsyncMock()
        sched._execution_manager.ledger = VirtualLedger()
        sched._state_persistence.get_state.return_value = "isolated"
        strategy = _ActiveUniverseStrategy(
            instance=MagicMock(),
            name="test_strat",
            universe_symbols=["AAPL"],
            rebalance_frequency="daily",
            min_warmup_bars=5,
            bracket_policy="exempt",
            bracket_config=None,
        )
        strategy.instance.generate_portfolio.side_effect = ValueError("no prices")
        sched._active_universe_strategies[strategy.name] = strategy
        sched._context.config.backtest.universe_computation_timeout_sec = 5

        async def _run() -> None:
            for _ in range(3):
                assert await sched._generate_portfolio(strategy, {}) is None
            assert sched._check_isolation(strategy)
            await asyncio.gather(*sched._alerts)

        asyncio.run(_run())
        reason = "3 consecutive failures: ValueError: no prices"
        sched._state_persistence.transition_state.assert_called_once_with("test_strat", "isolated", reason=reason)
        (severity, event, message, name), _ = sched._notifier.send_alert.await_args
        assert (severity, event, name) == ("CRITICAL", "strategy_stopped", "test_strat")
        assert reason in message
        assert not sched.runs("test_strat")
