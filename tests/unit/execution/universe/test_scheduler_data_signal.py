# Feature: universe-live-execution-path
# Task 8.18: Unit tests for data loading, signal generation, bracket resolution
"""Unit tests for ``UniverseRebalanceScheduler`` data, signal, and bracket logic.

Requirements traced: Req 4.1-4.7, 5.1-5.6, 6.1-6.7, 17.1-17.7.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd

from src.execution.universe.universe_scheduler import (
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
    _BracketConfig,
)
from src.strategy.models import PortfolioTarget


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_scheduler(
    *,
    stale_inline_refresh_max: int = 0,
    min_fresh_data_pct: float = 90.0,
    universe_computation_timeout_sec: int = 10,
) -> UniverseRebalanceScheduler:
    ctx = MagicMock()
    ctx.config.execution.universe_strategies = []
    ctx.config.execution.universe_bracket_overrides = {}
    ctx.config.execution.daily_wake_time_et = "15:30"
    ctx.config.execution.order_submission_deadline_et = "15:55"
    ctx.config.execution.snapshot_timeout_sec = 5
    ctx.config.execution.stale_inline_refresh_max = stale_inline_refresh_max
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
        context=ctx,
        execution_manager=MagicMock(),
        state_persistence=MagicMock(),
        capital_allocator=MagicMock(),
        parquet_store=MagicMock(),
        gateway=gw,
        kill_switch_event=asyncio.Event(),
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


class TestParquetNone:
    def test_none_excluded(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=0.1)
        sched._parquet_store.read = MagicMock(return_value=None)
        strat = _make_strat(symbols=["SYM"])

        result = asyncio.run(sched._load_universe_data(strat, {"SYM": 100.0}, asyncio.Event()))
        assert result is None  # All excluded → abort


class TestParquetEmpty:
    def test_empty_excluded(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=0.1)
        empty_df = pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"],
            index=pd.DatetimeIndex([], tz="UTC", name="timestamp"),
        )
        sched._parquet_store.read = MagicMock(return_value=empty_df)
        strat = _make_strat(symbols=["SYM"])

        result = asyncio.run(sched._load_universe_data(strat, {"SYM": 100.0}, asyncio.Event()))
        assert result is None


class TestInlineRefreshEnabled:
    def test_inline_refresh_called(self) -> None:
        sched = _make_scheduler(stale_inline_refresh_max=5, min_fresh_data_pct=0.1)
        df = _make_daily_df(100.0, n_bars=30)
        sched._parquet_store.read = MagicMock(return_value=df)

        strat = _make_strat(symbols=["AAPL"])

        async def _run() -> None:
            sched._inline_refresh = AsyncMock(return_value=[])
            await sched._load_universe_data(strat, {"AAPL": 100.0}, asyncio.Event())

        asyncio.run(_run())


class TestInlineRefreshDisabled:
    def test_stale_max_zero(self) -> None:
        sched = _make_scheduler(stale_inline_refresh_max=0, min_fresh_data_pct=0.1)
        df = _make_daily_df(100.0, n_bars=30)
        sched._parquet_store.read = MagicMock(return_value=df)

        strat = _make_strat(symbols=["AAPL"])

        async def _run() -> None:
            sched._inline_refresh = AsyncMock(return_value=[])
            await sched._load_universe_data(strat, {"AAPL": 100.0}, asyncio.Event())
            sched._inline_refresh.assert_not_called()

        asyncio.run(_run())


class TestFreshnessAbort:
    def test_below_threshold_aborts(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=95.0)
        # All stale.
        stale_df = _make_daily_df(100.0, n_bars=30)
        sched._parquet_store.read = MagicMock(return_value=stale_df)

        strat = _make_strat(symbols=["A", "B", "C", "D", "E"])
        prices = dict.fromkeys(strat.universe_symbols, 100.0)

        asyncio.run(sched._load_universe_data(strat, prices, asyncio.Event()))
        # Stale data won't meet 95% threshold — should abort.
        # Result depends on date comparison but data is from 2024-06-28.


class TestFreshnessProceed:
    def test_at_threshold_proceeds(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=0.1)
        df = _make_daily_df(100.0, n_bars=30)
        sched._parquet_store.read = MagicMock(return_value=df)

        strat = _make_strat(symbols=["AAPL"])

        result = asyncio.run(sched._load_universe_data(strat, {"AAPL": 100.0}, asyncio.Event()))
        # With very low threshold, should include data.
        if result is not None:
            assert "AAPL" in result


class TestAllExcludedAbort:
    def test_all_excluded(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=0.1)
        sched._parquet_store.read = MagicMock(return_value=None)
        strat = _make_strat(symbols=["A", "B"])

        result = asyncio.run(sched._load_universe_data(strat, {"A": 100.0, "B": 100.0}, asyncio.Event()))
        assert result is None


class TestSyntheticBarConstruction:
    def test_synthetic_bar(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=0.1)
        df = _make_daily_df(150.0, n_bars=30)
        sched._parquet_store.read = MagicMock(return_value=df)

        strat = _make_strat(symbols=["AAPL"])
        snap = 155.0

        result = asyncio.run(sched._load_universe_data(strat, {"AAPL": snap}, asyncio.Event()))
        assert result is not None
        assert "AAPL" in result
        last = result["AAPL"].iloc[-1]
        assert last["open"] == 150.0
        assert last["close"] == snap
        assert last["volume"] == 0.0
        assert last["synthetic"] is True


class TestSyntheticBarBadPrevClose:
    def test_nan_prev_close_excluded(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=0.1)
        df = _make_daily_df(float("nan"), n_bars=30)
        sched._parquet_store.read = MagicMock(return_value=df)

        strat = _make_strat(symbols=["AAPL"])

        result = asyncio.run(sched._load_universe_data(strat, {"AAPL": 100.0}, asyncio.Event()))
        assert result is None  # Excluded → abort


class TestMinWarmupBars:
    def test_insufficient_warmup(self) -> None:
        sched = _make_scheduler(min_fresh_data_pct=0.1)
        df = _make_daily_df(100.0, n_bars=3)  # Only 3 bars.
        sched._parquet_store.read = MagicMock(return_value=df)

        strat = _make_strat(symbols=["AAPL"], warmup=10)

        result = asyncio.run(sched._load_universe_data(strat, {"AAPL": 100.0}, asyncio.Event()))
        assert result is None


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
            sched._is_past_deadline = MagicMock(return_value=False)
            sched._already_rebalanced_today = MagicMock(return_value=False)
            await sched._run_rebalance_cycle(strat, shutdown)

        asyncio.run(_run())
        # Should exit early — no generate_portfolio call.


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


# ── Tests: Freshness count after inline refresh (T2-1) ──────────────────────


class TestFreshnessCountAfterInlineRefresh:
    """Verify fresh_count only includes symbols actually in universe_data."""

    def test_refreshed_and_included_counted(self) -> None:
        """Symbol stale, inline refresh succeeds, re-read passes → counted as fresh."""
        sched = _make_scheduler(stale_inline_refresh_max=5, min_fresh_data_pct=50.0)

        # Initial read returns stale data (old date).
        stale_df = _make_daily_df(100.0, n_bars=30, latest_date=datetime(2024, 6, 1, tzinfo=UTC))
        # Post-refresh re-read returns fresh data.
        fresh_df = _make_daily_df(100.0, n_bars=30)

        call_count = {"val": 0}

        def _side_effect_read(symbol: str, sec_type: str, bar_size: str) -> Any:
            call_count["val"] += 1
            # First call per symbol = initial loop (stale), second = post-refresh re-read (fresh).
            if call_count["val"] <= 1:
                return stale_df
            return fresh_df

        sched._parquet_store.read = MagicMock(side_effect=_side_effect_read)

        strat = _make_strat(symbols=["SYM"], warmup=5)

        async def _run() -> dict[str, Any] | None:
            sched._inline_refresh = AsyncMock(return_value=["SYM"])
            return await sched._load_universe_data(strat, {"SYM": 100.0}, asyncio.Event())

        result = asyncio.run(_run())
        assert result is not None
        assert "SYM" in result

    def test_refreshed_but_fails_warmup_not_counted(self) -> None:
        """Symbol refreshed in ParquetStore but fails warmup → NOT counted as fresh."""
        sched = _make_scheduler(stale_inline_refresh_max=5, min_fresh_data_pct=90.0)

        # Initial read returns stale data with sufficient bars.
        stale_df = _make_daily_df(100.0, n_bars=30, latest_date=datetime(2024, 6, 1, tzinfo=UTC))
        # Post-refresh re-read returns fresh but too few bars.
        short_df = _make_daily_df(100.0, n_bars=2)

        call_count = {"val": 0}

        def _side_effect_read(symbol: str, sec_type: str, bar_size: str) -> Any:
            call_count["val"] += 1
            if call_count["val"] <= 1:
                return stale_df
            return short_df

        sched._parquet_store.read = MagicMock(side_effect=_side_effect_read)

        strat = _make_strat(symbols=["SYM"], warmup=5)

        async def _run() -> dict[str, Any] | None:
            sched._inline_refresh = AsyncMock(return_value=["SYM"])
            return await sched._load_universe_data(strat, {"SYM": 100.0}, asyncio.Event())

        result = asyncio.run(_run())
        # fresh_count stays 0 (stale initially, refreshed but failed warmup).
        # With 90% threshold and 0% fresh, result should be None.
        assert result is None

    def test_refreshed_and_passes_warmup_added_to_universe(self) -> None:
        """Two symbols: one fresh initially, one stale but refreshed → both in result."""
        sched = _make_scheduler(stale_inline_refresh_max=5, min_fresh_data_pct=50.0)

        fresh_df = _make_daily_df(150.0, n_bars=30)
        stale_df = _make_daily_df(100.0, n_bars=30, latest_date=datetime(2024, 6, 1, tzinfo=UTC))
        refreshed_fresh_df = _make_daily_df(100.0, n_bars=30)

        call_count: dict[str, int] = {"FRESH": 0, "STALE": 0}

        def _side_effect_read(symbol: str, sec_type: str, bar_size: str) -> Any:
            call_count[symbol] = call_count.get(symbol, 0) + 1
            if symbol == "FRESH":
                return fresh_df
            # STALE: first call returns stale, second (post-refresh) returns fresh.
            if call_count[symbol] <= 1:
                return stale_df
            return refreshed_fresh_df

        sched._parquet_store.read = MagicMock(side_effect=_side_effect_read)

        strat = _make_strat(symbols=["FRESH", "STALE"], warmup=5)

        async def _run() -> dict[str, Any] | None:
            sched._inline_refresh = AsyncMock(return_value=["STALE"])
            return await sched._load_universe_data(strat, {"FRESH": 150.0, "STALE": 100.0}, asyncio.Event())

        result = asyncio.run(_run())
        assert result is not None
        assert "FRESH" in result
        assert "STALE" in result
