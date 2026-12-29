# Feature: universe-live-execution-path
# Tasks 8.8, 8.9, 8.13: Property tests for scheduler lifecycle
"""Property tests for ``UniverseRebalanceScheduler`` lifecycle behaviour.

Property 12: Name collision detection.
Property 8: Double-wake prevention.
Property 16: Consecutive failure isolation.

Requirements traced: Req 1.7, 2.5, 6.4, 6.5.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from src.execution.universe.universe_scheduler import (
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
)


# ── Helpers ──────────────────────────────────────────────────────────────────

_VALID_NAME_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789_"


def _strategy_name_st() -> st.SearchStrategy[str]:
    """Generate valid strategy names: [a-z][a-z0-9_]{0,15}."""
    return st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True)


def _make_scheduler(
    *,
    registry: dict[str, Any] | None = None,
    universe_strategies: list[str] | None = None,
) -> UniverseRebalanceScheduler:
    """Build a scheduler with mock dependencies."""
    ctx = MagicMock()
    ctx.config.execution.universe_strategies = universe_strategies or []
    ctx.config.execution.universe_bracket_overrides = {}
    ctx.config.execution.daily_wake_time_et = "15:30"
    ctx.config.execution.order_submission_deadline_et = "15:55"
    ctx.config.execution.snapshot_timeout_sec = 5
    ctx.config.backtest.universe_computation_timeout_sec = 10

    em = MagicMock()
    em.is_strategy_registered = MagicMock(side_effect=lambda n: n in (registry or {}))
    em.register_strategy = MagicMock()
    em.deregister_strategy = MagicMock()

    sp = MagicMock()
    sp.get_state = MagicMock(return_value=None)
    sp.register_strategy = MagicMock()
    sp.transition_state = MagicMock()
    sp.get_session_state = MagicMock(return_value={"phase": "operational"})

    ca = MagicMock()
    ca.validate_activation = MagicMock()

    sched = UniverseRebalanceScheduler(
        context=ctx,
        execution_manager=em,
        state_persistence=sp,
        capital_allocator=ca,
        parquet_store=MagicMock(),
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
    )
    return sched  # noqa: RET504


def _make_mock_strategy_class(name: str) -> type:
    """Create a mock strategy class that returns the given name."""

    class _MockStrat:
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

    return _MockStrat


# ── Property 12: Name collision detection ────────────────────────────────────


class TestProp12NameCollision:
    """Activation refused when strategy name is already in ExecutionManager."""

    @given(
        name=_strategy_name_st(),
        already_registered=st.booleans(),
    )
    @settings(max_examples=100, deadline=None)
    def test_prop_12_name_collision(self, name: str, already_registered: bool) -> None:
        registry: dict[str, Any] = {}
        if already_registered:
            registry[name] = MagicMock()

        sched = _make_scheduler(registry=registry)
        cls = _make_mock_strategy_class(name)
        result = sched._activate_strategy(cls, name)

        if already_registered:
            assert result is None, f"Should refuse collision for '{name}'"
        else:
            assert result is not None, f"Should accept unique name '{name}'"


# ── Property 8: Double-wake prevention ───────────────────────────────────────


class TestProp8DoubleWake:
    """_already_rebalanced_today delegates to StatePersistence.has_rebalance_for_date."""

    @given(
        name=_strategy_name_st(),
        has_row=st.booleans(),
    )
    @settings(max_examples=100, deadline=None)
    def test_prop_8_double_wake(self, name: str, has_row: bool) -> None:
        sched = _make_scheduler()
        now = datetime.now(UTC)

        # Mock the public method on state_persistence.
        sched._state_persistence.has_rebalance_for_date = MagicMock(return_value=has_row)

        result = sched._already_rebalanced_today(name, now)

        if has_row:
            assert result is True
        else:
            assert result is False


# ── Property 16: Consecutive failure isolation ───────────────────────────────


class TestProp16ConsecutiveFailureIsolation:
    """Isolation at exactly 3 consecutive failures; counter resets on success."""

    @given(
        outcomes=st.lists(st.booleans(), min_size=1, max_size=20),
    )
    @settings(max_examples=100, deadline=None)
    def test_prop_16_consecutive_failure_isolation(self, outcomes: list[bool]) -> None:
        sched = _make_scheduler()
        strat = _ActiveUniverseStrategy(
            instance=MagicMock(),
            name="test_strat",
            universe_symbols=["AAPL"],
            rebalance_frequency="daily",
            min_warmup_bars=20,
            bracket_policy="exempt",
            bracket_config=None,
            consecutive_failures=0,
        )
        sched._active_universe_strategies["test_strat"] = strat

        consecutive_failures = 0
        was_isolated = False

        for success in outcomes:
            if was_isolated:
                break
            if success:
                strat.consecutive_failures = 0
                consecutive_failures = 0
            else:
                strat.consecutive_failures += 1
                consecutive_failures += 1

            isolated = sched._check_isolation(strat)

            if consecutive_failures >= 3:
                assert isolated is True, f"Should isolate at {consecutive_failures} consecutive failures"
                was_isolated = True
            else:
                assert isolated is False, f"Should NOT isolate at {consecutive_failures} consecutive failures"
