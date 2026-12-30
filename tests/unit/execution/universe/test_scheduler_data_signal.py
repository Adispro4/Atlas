# Feature: universe-live-execution-path
# Task 8.18: Unit tests for signal generation, bracket resolution
"""Unit tests for ``UniverseRebalanceScheduler`` signal and bracket logic.

Requirements traced: Req 4.1-4.7, 5.1-5.6, 6.1-6.7, 17.1-17.7.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd

from src.execution.universe.universe_scheduler import (
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
    _BracketConfig,
)
from src.strategy.models import PortfolioTarget
from tests.unit.execution.universe.doubles import DAY, morning_inputs


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_scheduler(
    *,
    min_fresh_data_pct: float = 90.0,
    universe_computation_timeout_sec: int = 10,
) -> UniverseRebalanceScheduler:
    ctx = MagicMock()
    ctx.config.execution.universe_strategies = []
    ctx.config.execution.universe_bracket_overrides = {}
    ctx.config.execution.daily_wake_time_et = "15:30"
    ctx.config.execution.order_submission_deadline_et = "15:55"
    ctx.config.execution.min_fresh_data_pct = min_fresh_data_pct
    ctx.config.backtest.universe_computation_timeout_sec = universe_computation_timeout_sec

    counter = {"val": 8000}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    ctx.request_id_dispenser.next = _next

    gw = MagicMock()
    gw.request_historical_data = AsyncMock()
    gw.register_consumer = MagicMock()
    gw.deregister_consumer = MagicMock()

    return UniverseRebalanceScheduler(
        rates=MagicMock(to_base=MagicMock(return_value=Decimal(1))),
        context=ctx,
        execution_manager=MagicMock(),
        state_persistence=MagicMock(),
        capital_allocator=MagicMock(),
        parquet_store=MagicMock(),
        **morning_inputs(),
        kill_switch_event=asyncio.Event(),
        releases={},
    )


def _make_strat(
    name: str = "test",
    symbols: list[str] | None = None,
    warmup: int = 5,
    bracket_policy: str = "exempt",
    bracket_config: _BracketConfig | None = None,
) -> _ActiveUniverseStrategy:
    return _ActiveUniverseStrategy(
        instance=MagicMock(),
        name=name,
        universe_symbols=symbols or ["AAPL", "MSFT"],
        rebalance_frequency="daily",
        min_warmup_bars=warmup,
        bracket_policy=bracket_policy,
        bracket_config=bracket_config,
    )


def _make_daily_df(
    close_price: float = 150.0,
    n_bars: int = 30,
    latest_date: datetime | None = None,
) -> pd.DataFrame:
    if latest_date is None:
        # Default to yesterday (skipping weekends) so freshness check passes.
        latest_date = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        while latest_date.weekday() >= 5:
            latest_date -= timedelta(days=1)
    dates = pd.date_range(
        end=latest_date,
        periods=n_bars,
        freq="B",
        tz="UTC",
        name="timestamp",
    )
    return pd.DataFrame(
        {
            "open": [close_price - 1] * n_bars,
            "high": [close_price + 2] * n_bars,
            "low": [close_price - 2] * n_bars,
            "close": [close_price] * n_bars,
            "volume": [10000.0] * n_bars,
        },
        index=dates,
    )


# ── Tests: ParquetStore returns None → excluded ─────────────────────────────


class TestGeneratePortfolioTimeout:
    def test_timeout(self) -> None:
        sched = _make_scheduler(universe_computation_timeout_sec=1)
        strat = _make_strat()

        def _slow_generate(data: Any) -> dict[str, Any]:
            import time

            time.sleep(5)
            return {"positions": {}, "confidence": 0.5, "metadata": {}}

        strat.instance.generate_portfolio = _slow_generate

        result = asyncio.run(sched._generate_portfolio(strat, {"AAPL": _make_daily_df()}))
        assert result is None
        assert strat.consecutive_failures == 1


class TestGeneratePortfolioException:
    def test_exception(self) -> None:
        sched = _make_scheduler()
        strat = _make_strat()

        strat.instance.generate_portfolio = MagicMock(
            side_effect=RuntimeError("boom"),
        )

        result = asyncio.run(sched._generate_portfolio(strat, {"AAPL": _make_daily_df()}))
        assert result is None
        assert strat.consecutive_failures == 1


class TestGeneratePortfolioValidationFailure:
    def test_invalid_result(self) -> None:
        sched = _make_scheduler()
        strat = _make_strat()

        # Return something that won't validate.
        strat.instance.generate_portfolio = MagicMock(return_value="not_a_target")

        result = asyncio.run(sched._generate_portfolio(strat, {"AAPL": _make_daily_df()}))
        assert result is None
        assert strat.consecutive_failures == 1


class TestGeneratePortfolioSuccess:
    def test_success_resets_counter(self) -> None:
        sched = _make_scheduler()
        strat = _make_strat()
        strat.consecutive_failures = 2

        target = PortfolioTarget(
            positions={"AAPL": 0.5},
            confidence=0.8,
            metadata={"score": 1.0},
        )
        strat.instance.generate_portfolio = MagicMock(return_value=target)

        result = asyncio.run(sched._generate_portfolio(strat, {"AAPL": _make_daily_df()}))
        assert result is not None
        assert strat.consecutive_failures == 0


class TestFilterOutOfUniverse:
    def test_filtered(self) -> None:
        sched = _make_scheduler()
        strat = _make_strat(symbols=["AAPL"])

        target = PortfolioTarget(
            positions={"AAPL": 0.5, "GOOG": 0.3},
            confidence=0.8,
            metadata={},
        )
        strat.instance.generate_portfolio = MagicMock(return_value=target)

        result = asyncio.run(sched._generate_portfolio(strat, {"AAPL": _make_daily_df()}))
        assert result is not None
        assert "AAPL" in result.positions
        assert "GOOG" not in result.positions


class TestKillSwitchBeforePortfolio:
    def test_kill_switch(self) -> None:
        sched = _make_scheduler()
        strat = _make_strat()
        shutdown = asyncio.Event()

        sched._kill_switch_event.set()

        async def _run() -> None:
            assert await sched._run_rebalance_cycle(strat, DAY, shutdown) == (False, None)

        asyncio.run(_run())
        strat.instance.generate_portfolio.assert_not_called()


class TestBracketPolicyResolution:
    def test_config_override_wins(self) -> None:
        ovr = MagicMock()
        ovr.bracket_policy = "atr_bracket"
        ovr.atr_period = 14
        ovr.stop_loss_atr_multiplier = 2.0
        ovr.take_profit_atr_multiplier = 3.0

        sched = _make_scheduler()
        sched._context.config.execution.universe_bracket_overrides = {"test": ovr}

        instance = MagicMock()
        instance.bracket_policy = "exempt"

        policy, config = sched._resolve_bracket_policy_for_activation(instance, "test")
        assert policy == "atr_bracket"
        assert config is not None
        assert config.atr_period == 14

    def test_strategy_property_used(self) -> None:
        sched = _make_scheduler()
        instance = MagicMock()
        instance.bracket_policy = "atr_bracket"

        policy, config = sched._resolve_bracket_policy_for_activation(instance, "test")
        assert policy == "atr_bracket"
        assert config is not None

    def test_exempt_default(self) -> None:
        sched = _make_scheduler()
        instance = MagicMock()
        instance.bracket_policy = "exempt"

        policy, config = sched._resolve_bracket_policy_for_activation(instance, "test")
        assert policy == "exempt"
        assert config is None


class TestATRBracketComputation:
    def test_buy_sl_below_tp_above(self) -> None:
        sched = _make_scheduler()
        df = _make_daily_df(100.0, n_bars=30)
        bc = _BracketConfig(atr_period=14, stop_loss_atr_multiplier=2.0, take_profit_atr_multiplier=3.0)

        sl, tp = sched._compute_bracket_prices("AAPL", "BUY", 100.0, df, bc)
        assert sl < 100.0
        assert tp > 100.0

    def test_sell_sl_above_tp_below(self) -> None:
        sched = _make_scheduler()
        df = _make_daily_df(100.0, n_bars=30)
        bc = _BracketConfig(atr_period=14, stop_loss_atr_multiplier=2.0, take_profit_atr_multiplier=3.0)

        sl, tp = sched._compute_bracket_prices("AAPL", "SELL", 100.0, df, bc)
        assert sl > 100.0
        assert tp < 100.0


class TestATRInsufficientData:
    def test_fallback_to_sentinel(self) -> None:
        sched = _make_scheduler()
        df = _make_daily_df(100.0, n_bars=3)  # Very few bars.
        bc = _BracketConfig(atr_period=14)

        sl, tp = sched._compute_bracket_prices("AAPL", "BUY", 100.0, df, bc)
        assert sl == 0.01
        assert tp == 0.01
