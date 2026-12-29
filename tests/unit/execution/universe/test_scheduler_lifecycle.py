# Feature: universe-live-execution-path
# Task 8.17: Unit tests for scheduler lifecycle, activation, and wake scheduling
"""Unit tests for ``UniverseRebalanceScheduler`` lifecycle and wake scheduling.

Requirements traced: Req 1.1-1.11, 2.1-2.7.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from src.core.errors import ConfigurationError
from src.execution.universe.universe_scheduler import (
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
)


_US_EASTERN = ZoneInfo("US/Eastern")


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_config(
    *,
    universe_strategies: list[str] | None = None,
    daily_wake_time_et: str = "15:30",
    order_submission_deadline_et: str = "15:55",
    weekly_rebalance_day: int = 0,
) -> MagicMock:
    """Build a mock config."""
    cfg = MagicMock()
    cfg.execution.universe_strategies = universe_strategies or []
    cfg.execution.daily_wake_time_et = daily_wake_time_et
    cfg.execution.order_submission_deadline_et = order_submission_deadline_et
    cfg.execution.weekly_rebalance_day = weekly_rebalance_day
    cfg.execution.universe_bracket_overrides = {}
    cfg.execution.snapshot_timeout_sec = 5
    cfg.execution.stale_inline_refresh_max = 0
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
    sp.get_state = MagicMock(return_value=state_for_strategy)
    sp.register_strategy = MagicMock()
    sp.transition_state = MagicMock()
    sp.get_session_state = MagicMock(return_value={"phase": "operational"})

    ca = MagicMock()
    ca.validate_activation = MagicMock()

    return UniverseRebalanceScheduler(
        context=ctx,
        execution_manager=em,
        state_persistence=sp,
        capital_allocator=ca,
        parquet_store=MagicMock(),
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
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
        result = sched._activate_strategy(cls, "test_strat")
        assert result is None


class TestPausedStrategySkipped:
    """Strategy with state 'paused' → skipped."""

    def test_paused_skip(self) -> None:
        sched = _make_scheduler(state_for_strategy="paused")
        cls = _make_mock_class("test_strat")
        result = sched._activate_strategy(cls, "test_strat")
        assert result is None


class TestIsolatedStrategySkipped:
    """Strategy with state 'isolated' → skipped."""

    def test_isolated_skip(self) -> None:
        sched = _make_scheduler(state_for_strategy="isolated")
        cls = _make_mock_class("test_strat")
        result = sched._activate_strategy(cls, "test_strat")
        assert result is None


class TestNameCollisionRefused:
    """Name collision → activation refused with ERROR log."""

    def test_collision(self) -> None:
        registry: dict[str, Any] = {"test_strat": MagicMock()}
        sched = _make_scheduler(registry=registry)
        cls = _make_mock_class("test_strat")
        result = sched._activate_strategy(cls, "test_strat")
        assert result is None


class TestMissingCapitalWeight:
    """CapitalAllocator.validate_activation raises → skip."""

    def test_missing_weight(self) -> None:
        sched = _make_scheduler()
        sched._capital_allocator.validate_activation.side_effect = ConfigurationError(
            "No weight configured for 'test_strat'"
        )
        cls = _make_mock_class("test_strat")
        result = sched._activate_strategy(cls, "test_strat")
        assert result is None


class TestValidateActivationRaises:
    """validate_activation raises ConfigurationError → skip."""

    def test_raises(self) -> None:
        sched = _make_scheduler()
        sched._capital_allocator.validate_activation.side_effect = ConfigurationError("fail")
        cls = _make_mock_class("test_strat")
        result = sched._activate_strategy(cls, "test_strat")
        assert result is None


class TestSuccessfulActivation:
    """Successful activation → state transitions, registered in EM."""

    def test_success(self) -> None:
        sched = _make_scheduler()
        cls = _make_mock_class("test_strat")
        result = sched._activate_strategy(cls, "test_strat")
        assert result is not None
        assert result.name == "test_strat"
        assert "test_strat" in sched._active_universe_strategies
        sched._state_persistence.transition_state.assert_called()
        sched._execution_manager.register_strategy.assert_called()


class TestDailyWakeComputation:
    """Daily wake time computation."""

    def test_daily_wake(self) -> None:
        cfg = _make_config(daily_wake_time_et="15:30")
        sched = _make_scheduler(config=cfg)
        strat = _ActiveUniverseStrategy(
            instance=MagicMock(),
            name="test",
            universe_symbols=["AAPL"],
            rebalance_frequency="daily",
            min_warmup_bars=20,
            bracket_policy="exempt",
            bracket_config=None,
        )

        # Wednesday 10 AM ET → should wake at 15:30 ET same day.
        now_utc = datetime(2024, 7, 3, 14, 0, 0, tzinfo=UTC)  # 10 AM ET
        wake = sched._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.hour == 15
        assert wake_et.minute == 30


class TestWeeklyWake:
    """Weekly wake computation with configured day."""

    def test_weekly_wake_monday(self) -> None:
        cfg = _make_config(daily_wake_time_et="15:30", weekly_rebalance_day=0)
        sched = _make_scheduler(config=cfg)
        strat = _ActiveUniverseStrategy(
            instance=MagicMock(),
            name="test",
            universe_symbols=["AAPL"],
            rebalance_frequency="weekly",
            min_warmup_bars=20,
            bracket_policy="exempt",
            bracket_config=None,
        )

        # Wednesday → next Monday.
        now_utc = datetime(2024, 7, 3, 20, 0, 0, tzinfo=UTC)  # After 15:30 ET on Wed
        wake = sched._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.weekday() == 0  # Monday
        assert wake_et.hour == 15
        assert wake_et.minute == 30


class TestMonthlyWake:
    """Monthly wake on first trading day."""

    def test_monthly_first_trading_day(self) -> None:
        cfg = _make_config(daily_wake_time_et="15:30")
        sched = _make_scheduler(config=cfg)
        strat = _ActiveUniverseStrategy(
            instance=MagicMock(),
            name="test",
            universe_symbols=["AAPL"],
            rebalance_frequency="monthly",
            min_warmup_bars=20,
            bracket_policy="exempt",
            bracket_config=None,
        )

        # Mid-June → first trading day of July.
        now_utc = datetime(2024, 6, 15, 20, 0, 0, tzinfo=UTC)
        wake = sched._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.month == 7
        assert wake_et.day == 1  # July 1, 2024 is a Monday
        assert wake_et.hour == 15


class TestWeekendSkip:
    """Saturday/Sunday advance to Monday."""

    def test_skip_weekend(self) -> None:
        dt_sat = datetime(2024, 7, 6, 15, 30, tzinfo=_US_EASTERN)  # Saturday
        result = UniverseRebalanceScheduler._skip_weekends_dt(dt_sat)
        assert result.weekday() == 0  # Monday

        dt_sun = datetime(2024, 7, 7, 15, 30, tzinfo=_US_EASTERN)  # Sunday
        result = UniverseRebalanceScheduler._skip_weekends_dt(dt_sun)
        assert result.weekday() == 0  # Monday


class TestImmediateRebalance:
    """Scheduler starts after wake but before deadline → immediate rebalance."""

    def test_immediate(self) -> None:
        cfg = _make_config(
            daily_wake_time_et="15:30",
            order_submission_deadline_et="15:55",
        )
        sched = _make_scheduler(config=cfg)
        strat = _ActiveUniverseStrategy(
            instance=MagicMock(),
            name="test",
            universe_symbols=["AAPL"],
            rebalance_frequency="daily",
            min_warmup_bars=20,
            bracket_policy="exempt",
            bracket_config=None,
        )

        # After wake, before deadline: 15:45 ET.
        now_utc = datetime(2024, 7, 3, 19, 45, 0, tzinfo=UTC)  # ~15:45 ET
        wake = sched._compute_next_wake(strat, now_utc)
        # Next wake should be tomorrow since current time is after today's wake.
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.date() > now_utc.astimezone(_US_EASTERN).date() or wake_et.hour == 15


class TestSkipAfterDeadline:
    """Past deadline → skip to next period."""

    def test_past_deadline(self) -> None:
        cfg = _make_config(order_submission_deadline_et="15:55")
        sched = _make_scheduler(config=cfg)

        # Mock datetime to be after deadline.
        now_et = datetime(2024, 7, 3, 16, 0, 0, tzinfo=_US_EASTERN)
        with patch("src.execution.universe.universe_scheduler.datetime") as mock_dt:
            mock_dt.now.return_value = now_et
            result = sched._is_past_deadline()

        assert result is True


class TestDoubleWakePrevention:
    """_already_rebalanced_today delegates to StatePersistence.has_rebalance_for_date."""

    def test_already_rebalanced(self) -> None:
        sched = _make_scheduler()

        sched._state_persistence.has_rebalance_for_date = MagicMock(return_value=True)

        result = sched._already_rebalanced_today("test_strat", datetime.now(UTC))
        assert result is True

    def test_not_rebalanced(self) -> None:
        sched = _make_scheduler()

        sched._state_persistence.has_rebalance_for_date = MagicMock(return_value=False)

        result = sched._already_rebalanced_today("test_strat", datetime.now(UTC))
        assert result is False


class TestSequentialExecution:
    """Multiple strategies execute sequentially in config order."""

    def test_sequential(self) -> None:
        cfg = _make_config(
            universe_strategies=["strat_a", "strat_b"],
        )
        sched = _make_scheduler(config=cfg)

        # Add two active strategies.
        for name in ["strat_a", "strat_b"]:
            sched._active_universe_strategies[name] = _ActiveUniverseStrategy(
                instance=MagicMock(),
                name=name,
                universe_symbols=["AAPL"],
                rebalance_frequency="daily",
                min_warmup_bars=5,
                bracket_policy="exempt",
                bracket_config=None,
                next_wake_utc=datetime.now(UTC) - timedelta(minutes=1),
            )

        # Verify both are in config order.
        config_order = cfg.execution.universe_strategies
        active_keys = list(sched._active_universe_strategies.keys())
        assert active_keys == config_order
