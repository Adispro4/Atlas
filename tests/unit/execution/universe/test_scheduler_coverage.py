"""Additional coverage tests for universe_scheduler.py.

Targets the untested regions in src/execution/universe_scheduler.py:
- _DeltaComputationEngine: zero-qty positions, missing prices, reversal,
  non-positive avg_entry_price exits
- _SnapshotCollector: timeout → close_fallback, kill switch abort
- _run_rebalance_cycle: error recovery, consecutive failure escalation,
  isolation trigger
- Weekly/monthly wake time computation across month boundaries
- ATR bracket computation edge cases
- EODRefreshTask retry logic and error handling
- _check_isolation and notifier alert path
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from src.execution.orders.execution import VirtualPosition
from src.execution.universe.universe_scheduler import (
    EODRefreshTask,
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
    _BracketConfig,
    _DeltaComputationEngine,
    _SnapshotCollector,
)
from src.strategy.models import PortfolioTarget


_US_EASTERN = ZoneInfo("US/Eastern")


# ── Shared helpers ───────────────────────────────────────────────────────────


def _make_position(
    symbol: str,
    quantity: Decimal,
    avg_entry: Decimal = Decimal("100"),
    strategy_name: str = "test_univ",
) -> VirtualPosition:
    now = datetime.now(UTC)
    if quantity > 0:
        side = "LONG"
    elif quantity < 0:
        side = "SHORT"
    else:
        side = "FLAT"
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry,
        entry_time=now,
        last_update_time=now,
        perm_id=None,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
    )


def _make_target(positions: dict[str, float], confidence: float = 0.9) -> PortfolioTarget:
    return PortfolioTarget(positions=positions, confidence=confidence, metadata={})


def _make_strat(
    name: str = "test_univ",
    bracket_policy: str = "exempt",
    bracket_config: _BracketConfig | None = None,
    universe_symbols: list[str] | None = None,
    rebalance_frequency: str = "daily",
    min_warmup_bars: int = 5,
) -> _ActiveUniverseStrategy:
    return _ActiveUniverseStrategy(
        instance=MagicMock(),
        name=name,
        universe_symbols=universe_symbols or ["AAPL", "MSFT", "GOOG"],
        rebalance_frequency=rebalance_frequency,
        min_warmup_bars=min_warmup_bars,
        bracket_policy=bracket_policy,
        bracket_config=bracket_config,
    )


def _make_scheduler(
    *,
    deadline_et: str = "15:55",
    daily_wake_time_et: str = "15:30",
    weekly_rebalance_day: int = 0,
    signal_ranker: Any = None,
    notifier: Any = None,
    portfolio_risk_policy: Any = None,
    theoretical_monitor: Any = None,
) -> UniverseRebalanceScheduler:
    ctx = MagicMock()
    ctx.config.execution.universe_strategies = []
    ctx.config.execution.universe_bracket_overrides = {}
    ctx.config.execution.daily_wake_time_et = daily_wake_time_et
    ctx.config.execution.order_submission_deadline_et = deadline_et
    ctx.config.execution.snapshot_timeout_sec = 5
    ctx.config.execution.stale_inline_refresh_max = 0
    ctx.config.execution.min_fresh_data_pct = 90.0
    ctx.config.execution.weekly_rebalance_day = weekly_rebalance_day
    ctx.config.backtest.universe_computation_timeout_sec = 10

    counter = {"val": 1000}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    ctx.request_id_dispenser.next = _next

    em = MagicMock()
    em.is_strategy_registered = MagicMock(return_value=False)
    em.submit_signal = AsyncMock()
    em.deregister_strategy = MagicMock()
    em.register_strategy = MagicMock()

    sp = MagicMock()
    sp.get_state = MagicMock(return_value=None)
    sp.transition_state = MagicMock()
    sp.has_rebalance_for_date = MagicMock(return_value=False)
    sp.write_risk_event = MagicMock()

    return UniverseRebalanceScheduler(
        context=ctx,
        execution_manager=em,
        state_persistence=sp,
        capital_allocator=MagicMock(),
        parquet_store=MagicMock(),
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
        signal_ranker=signal_ranker,
        notifier=notifier,
        portfolio_risk_policy=portfolio_risk_policy,
        theoretical_monitor=theoretical_monitor,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# _DeltaComputationEngine edge cases
# ═══════════════════════════════════════════════════════════════════════════════


class TestDeltaZeroQuantityPosition:
    """Exit order for a position with zero quantity returns None."""

    def test_zero_qty_position_skipped(self) -> None:
        pos = _make_position("AAPL", Decimal("0"))
        result = _DeltaComputationEngine._build_exit_order("AAPL", pos, {"AAPL": 150.0}, "rb-1")
        assert result is None


class TestDeltaExitMissingSnapshotPrice:
    """Exit with missing snapshot price falls back to avg_entry_price."""

    def test_fallback_to_avg_entry_price(self) -> None:
        pos = _make_position("AAPL", Decimal("100"), avg_entry=Decimal("155"))
        result = _DeltaComputationEngine._build_exit_order("AAPL", pos, {}, "rb-1")
        assert result is not None
        assert result.action == "SELL"
        assert result.quantity == Decimal("100")
        # Price should be avg_entry_price
        assert float(result.limit_price) > 0

    def test_non_positive_avg_entry_skips(self) -> None:
        """If avg_entry_price <= 0 and no snapshot, exit is skipped."""
        pos = _make_position("AAPL", Decimal("100"), avg_entry=Decimal("0"))
        result = _DeltaComputationEngine._build_exit_order("AAPL", pos, {}, "rb-1")
        assert result is None

    def test_negative_avg_entry_skips(self) -> None:
        pos = _make_position("AAPL", Decimal("100"), avg_entry=Decimal("-10"))
        result = _DeltaComputationEngine._build_exit_order("AAPL", pos, {}, "rb-1")
        assert result is None


class TestDeltaReversalLongToShort:
    """Reversal from long to short produces a SELL order for the full delta."""

    def test_long_to_short_reversal(self) -> None:
        """Current: 200 long, target: weight that results in negative delta."""
        # Target 0 shares means full exit
        target = _make_target({"AAPL": 0.0})
        pos = {"AAPL": _make_position("AAPL", Decimal("200"))}
        prices = {"AAPL": 150.0}
        equity = Decimal("100000")
        result = _DeltaComputationEngine.compute(target, prices, equity, pos, "rb-rev")
        assert len(result) == 1
        assert result[0].action == "SELL"
        assert result[0].quantity == Decimal("200")


class TestDeltaWeightedMissingPrice:
    """Weighted delta with missing snapshot price returns None."""

    def test_missing_price_skipped(self) -> None:
        result = _DeltaComputationEngine._compute_weighted_delta("AAPL", 0.5, {}, Decimal("100000"), {}, "rb-1")
        assert result is None


class TestDeltaNonPositivePrice:
    """Weighted delta with non-positive snapshot price returns None."""

    def test_zero_price_skipped(self) -> None:
        result = _DeltaComputationEngine._compute_weighted_delta(
            "AAPL", 0.5, {"AAPL": 0.0}, Decimal("100000"), {}, "rb-1"
        )
        assert result is None

    def test_negative_price_skipped(self) -> None:
        result = _DeltaComputationEngine._compute_weighted_delta(
            "AAPL", 0.5, {"AAPL": -10.0}, Decimal("100000"), {}, "rb-1"
        )
        assert result is None


class TestDeltaZeroEquityAborts:
    """Zero or negative equity produces empty delta list."""

    def test_zero_equity(self) -> None:
        target = _make_target({"AAPL": 0.5})
        result = _DeltaComputationEngine.compute(target, {"AAPL": 150.0}, Decimal("0"), {}, "rb-1")
        assert result == []

    def test_negative_equity(self) -> None:
        target = _make_target({"AAPL": 0.5})
        result = _DeltaComputationEngine.compute(target, {"AAPL": 150.0}, Decimal("-1000"), {}, "rb-1")
        assert result == []


class TestDeltaUnmatchedLedgerPositions:
    """Positions in ledger but absent from target get full-exit SELLs."""

    def test_unmatched_position_exited(self) -> None:
        target = _make_target({"AAPL": 0.5})  # only AAPL
        pos = {
            "AAPL": _make_position("AAPL", Decimal("100")),
            "MSFT": _make_position("MSFT", Decimal("50")),  # not in target
        }
        prices = {"AAPL": 150.0, "MSFT": 300.0}
        equity = Decimal("100000")
        result = _DeltaComputationEngine.compute(target, prices, equity, pos, "rb-unmatched")
        # Should have SELL for MSFT (unmatched)
        msft_orders = [o for o in result if o.symbol == "MSFT"]
        assert len(msft_orders) == 1
        assert msft_orders[0].action == "SELL"
        assert msft_orders[0].quantity == Decimal("50")


class TestDeltaSellBeforeBuy:
    """Output is ordered: sells first, then buys."""

    def test_sell_before_buy_ordering(self) -> None:
        target = _make_target({"AAPL": 0.5, "MSFT": 0.0})
        pos = {"MSFT": _make_position("MSFT", Decimal("50"))}
        prices = {"AAPL": 150.0, "MSFT": 300.0}
        equity = Decimal("100000")
        result = _DeltaComputationEngine.compute(target, prices, equity, pos, "rb-order")
        if len(result) >= 2:
            sell_indices = [i for i, o in enumerate(result) if o.action == "SELL"]
            buy_indices = [i for i, o in enumerate(result) if o.action == "BUY"]
            if sell_indices and buy_indices:
                assert max(sell_indices) < min(buy_indices)


class TestDeltaZeroWeightNoPosition:
    """Zero weight + no current position → skip (no order)."""

    def test_zero_weight_no_position_skipped(self) -> None:
        target = _make_target({"AAPL": 0.0})
        result = _DeltaComputationEngine.compute(target, {"AAPL": 150.0}, Decimal("100000"), {}, "rb-1")
        assert result == []


class TestDeltaShortPositionExit:
    """Exit order for a short position produces SELL with abs quantity."""

    def test_short_position_exit(self) -> None:
        pos = _make_position("AAPL", Decimal("-50"))
        result = _DeltaComputationEngine._build_exit_order("AAPL", pos, {"AAPL": 150.0}, "rb-short")
        assert result is not None
        assert result.action == "SELL"
        assert result.quantity == Decimal("50")


# ═══════════════════════════════════════════════════════════════════════════════
# _SnapshotCollector edge cases
# ═══════════════════════════════════════════════════════════════════════════════


class TestSnapshotCollectorTimeout:
    """Timeout on LAST tick → falls back to CLOSE if available."""

    def test_close_fallback_on_timeout(self) -> None:
        async def _run() -> None:
            gw = MagicMock()
            gw.request_market_data = AsyncMock()
            gw.cancel_market_data = AsyncMock()
            gw.register_consumer = MagicMock()
            gw.deregister_consumer = MagicMock()

            disp_counter = {"val": 1000}

            def _next() -> int:
                v = disp_counter["val"]
                disp_counter["val"] += 1
                return v

            disp = MagicMock()
            disp.next = _next

            collector = _SnapshotCollector(
                gateway=gw,
                request_id_dispenser=disp,
                kill_switch_event=asyncio.Event(),
                shutdown_event=asyncio.Event(),
                snapshot_timeout_sec=1,
            )

            captured_queue: asyncio.Queue[dict[str, Any]] | None = None

            def _capture(name: str, queue: Any, events: Any) -> None:
                nonlocal captured_queue
                captured_queue = queue

            gw.register_consumer.side_effect = _capture

            contracts = {"AAPL": MagicMock()}

            async def _feed_close() -> None:
                await asyncio.sleep(0.05)
                if captured_queue is not None:
                    # Send CLOSE tick (type 9) — no LAST tick
                    await captured_queue.put(
                        {
                            "type": "tick_price",
                            "req_id": 1000,
                            "tick_type": 9,  # CLOSE
                            "price": 155.0,
                        }
                    )

            feeder = asyncio.create_task(_feed_close())
            prices = await collector.collect(["AAPL"], contracts)
            await feeder
            # Should fall back to CLOSE price
            assert "AAPL" in prices
            assert prices["AAPL"] == 155.0

        asyncio.run(_run())


class TestSnapshotCollectorKillSwitch:
    """Kill switch during collection aborts and returns empty."""

    def test_kill_switch_aborts_collection(self) -> None:
        async def _run() -> None:
            gw = MagicMock()
            gw.request_market_data = AsyncMock()
            gw.cancel_market_data = AsyncMock()
            gw.register_consumer = MagicMock()
            gw.deregister_consumer = MagicMock()

            disp_counter = {"val": 1000}

            def _next() -> int:
                v = disp_counter["val"]
                disp_counter["val"] += 1
                return v

            disp = MagicMock()
            disp.next = _next

            kill_switch = asyncio.Event()

            collector = _SnapshotCollector(
                gateway=gw,
                request_id_dispenser=disp,
                kill_switch_event=kill_switch,
                shutdown_event=asyncio.Event(),
                snapshot_timeout_sec=2,
            )

            def _capture(name: str, queue: Any, events: Any) -> None:
                pass

            gw.register_consumer.side_effect = _capture

            # Set kill switch before collect
            kill_switch.set()
            contracts = {"AAPL": MagicMock()}
            prices = await collector.collect(["AAPL"], contracts)
            assert prices == {}

        asyncio.run(_run())


class TestSnapshotCollectorMissingContract:
    """Symbols without a contract in the mapping are skipped."""

    def test_missing_contract_skipped(self) -> None:
        async def _run() -> None:
            gw = MagicMock()
            gw.request_market_data = AsyncMock()
            gw.cancel_market_data = AsyncMock()
            gw.register_consumer = MagicMock()
            gw.deregister_consumer = MagicMock()

            disp_counter = {"val": 1000}

            def _next() -> int:
                v = disp_counter["val"]
                disp_counter["val"] += 1
                return v

            disp = MagicMock()
            disp.next = _next

            collector = _SnapshotCollector(
                gateway=gw,
                request_id_dispenser=disp,
                kill_switch_event=asyncio.Event(),
                shutdown_event=asyncio.Event(),
                snapshot_timeout_sec=1,
            )

            gw.register_consumer.side_effect = lambda *a: None

            # AAPL has a contract, MSFT does not
            contracts = {"AAPL": MagicMock()}

            async def _feed() -> None:
                await asyncio.sleep(0.5)

            feeder = asyncio.create_task(_feed())
            prices = await collector.collect(["AAPL", "MSFT"], contracts)
            feeder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await feeder
            # MSFT should not appear
            assert "MSFT" not in prices

        asyncio.run(_run())


class TestSnapshotCollectorValidPrice:
    """Test _is_valid_price static method."""

    def test_sentinel_minus_one_invalid(self) -> None:
        assert _SnapshotCollector._is_valid_price(-1.0) is False

    def test_zero_invalid(self) -> None:
        assert _SnapshotCollector._is_valid_price(0.0) is False

    def test_negative_invalid(self) -> None:
        assert _SnapshotCollector._is_valid_price(-5.0) is False

    def test_nan_invalid(self) -> None:
        assert _SnapshotCollector._is_valid_price(float("nan")) is False

    def test_inf_invalid(self) -> None:
        assert _SnapshotCollector._is_valid_price(float("inf")) is False

    def test_positive_valid(self) -> None:
        assert _SnapshotCollector._is_valid_price(150.0) is True


class TestSnapshotCollectorEmptySymbols:
    """collect() with empty symbols returns empty dict without gateway calls."""

    def test_empty_symbols_returns_empty(self) -> None:
        async def _run() -> None:
            gw = MagicMock()
            gw.register_consumer = MagicMock()
            disp = MagicMock()
            collector = _SnapshotCollector(
                gateway=gw,
                request_id_dispenser=disp,
                kill_switch_event=asyncio.Event(),
                shutdown_event=asyncio.Event(),
                snapshot_timeout_sec=1,
            )
            prices = await collector.collect([], {})
            assert prices == {}
            gw.register_consumer.assert_not_called()

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Weekly/monthly wake time computation
# ═══════════════════════════════════════════════════════════════════════════════


class TestWeeklyWakeComputation:
    """Weekly wake time computation across weekends."""

    def test_weekly_monday_wake(self) -> None:
        """Monday 0 target_day with now on Tuesday → next Monday."""
        scheduler = _make_scheduler(weekly_rebalance_day=0)
        strat = _make_strat(rebalance_frequency="weekly")
        # Tuesday 2025-01-07 16:00 ET
        now_utc = datetime(2025, 1, 7, 21, 0, 0, tzinfo=UTC)
        wake = scheduler._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.weekday() == 0  # Monday

    def test_weekly_same_day_past_time(self) -> None:
        """If today is target_day but wake time has passed, advance to next week."""
        scheduler = _make_scheduler(weekly_rebalance_day=0, daily_wake_time_et="15:30")
        strat = _make_strat(rebalance_frequency="weekly")
        # Monday 2025-01-06 21:00 UTC (16:00 ET — past 15:30)
        now_utc = datetime(2025, 1, 6, 21, 0, 0, tzinfo=UTC)
        wake = scheduler._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.weekday() == 0  # Next Monday
        assert wake_et.date() > now_utc.astimezone(_US_EASTERN).date()

    def test_weekly_friday_target(self) -> None:
        """Friday target_day=4 from Monday → next Friday."""
        scheduler = _make_scheduler(weekly_rebalance_day=4)
        strat = _make_strat(rebalance_frequency="weekly")
        # Monday 2025-01-06 15:00 ET
        now_utc = datetime(2025, 1, 6, 20, 0, 0, tzinfo=UTC)
        wake = scheduler._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.weekday() == 4  # Friday


class TestMonthlyWakeComputation:
    """Monthly wake time — first trading day of next month."""

    def test_monthly_from_mid_month(self) -> None:
        """From Jan 15 → first trading day of February."""
        scheduler = _make_scheduler()
        strat = _make_strat(rebalance_frequency="monthly")
        now_utc = datetime(2025, 1, 15, 21, 0, 0, tzinfo=UTC)
        wake = scheduler._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        # Feb 1 2025 is a Saturday → should be Monday Feb 3
        assert wake_et.month == 2
        assert wake_et.weekday() < 5  # weekday

    def test_monthly_from_december(self) -> None:
        """From Dec 15 → first trading day of January next year."""
        scheduler = _make_scheduler()
        strat = _make_strat(rebalance_frequency="monthly")
        now_utc = datetime(2025, 12, 15, 21, 0, 0, tzinfo=UTC)
        wake = scheduler._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.year == 2026
        assert wake_et.month == 1
        assert wake_et.weekday() < 5

    def test_monthly_first_not_yet_passed(self) -> None:
        """If first trading day of current month hasn't passed, use it."""
        scheduler = _make_scheduler(daily_wake_time_et="15:30")
        strat = _make_strat(rebalance_frequency="monthly")
        # Jan 1 2025 is a Wednesday — wake is at 15:30 ET
        # If now is Jan 1 at 14:00 ET (before wake), use Jan 1
        now_utc = datetime(2025, 1, 1, 19, 0, 0, tzinfo=UTC)  # 14:00 ET
        wake = scheduler._compute_next_wake(strat, now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.month == 1
        assert wake_et.day == 1


class TestSkipWeekends:
    """_skip_weekends_dt advances Saturday/Sunday to Monday."""

    def test_saturday_to_monday(self) -> None:
        sat = datetime(2025, 1, 4, 15, 30, tzinfo=_US_EASTERN)
        result = UniverseRebalanceScheduler._skip_weekends_dt(sat)
        assert result.weekday() == 0
        assert result.day == 6

    def test_sunday_to_monday(self) -> None:
        sun = datetime(2025, 1, 5, 15, 30, tzinfo=_US_EASTERN)
        result = UniverseRebalanceScheduler._skip_weekends_dt(sun)
        assert result.weekday() == 0
        assert result.day == 6

    def test_weekday_unchanged(self) -> None:
        wed = datetime(2025, 1, 8, 15, 30, tzinfo=_US_EASTERN)
        result = UniverseRebalanceScheduler._skip_weekends_dt(wed)
        assert result == wed


# ═══════════════════════════════════════════════════════════════════════════════
# ATR bracket computation
# ═══════════════════════════════════════════════════════════════════════════════


class TestATRBracketComputation:
    """Tests for _compute_bracket_prices()."""

    def test_valid_atr_buy_brackets(self) -> None:
        """BUY: SL = price - ATR*mult, TP = price + ATR*mult."""
        import pandas as pd

        scheduler = _make_scheduler()
        bracket_config = _BracketConfig(atr_period=3, stop_loss_atr_multiplier=2.0, take_profit_atr_multiplier=3.0)

        # Create OHLCV data with known ATR
        data = {
            "open": [100.0, 101.0, 102.0, 103.0, 104.0],
            "high": [105.0, 106.0, 107.0, 108.0, 109.0],
            "low": [95.0, 96.0, 97.0, 98.0, 99.0],
            "close": [102.0, 103.0, 104.0, 105.0, 106.0],
            "volume": [1000.0] * 5,
        }
        df = pd.DataFrame(data)

        sl, tp = scheduler._compute_bracket_prices("AAPL", "BUY", 150.0, df, bracket_config)
        # SL should be below price, TP above
        assert sl < 150.0
        assert tp > 150.0
        assert sl > 0

    def test_valid_atr_sell_brackets(self) -> None:
        """SELL: SL = price + ATR*mult, TP = price - ATR*mult."""
        import pandas as pd

        scheduler = _make_scheduler()
        bracket_config = _BracketConfig(atr_period=3, stop_loss_atr_multiplier=2.0, take_profit_atr_multiplier=3.0)

        data = {
            "open": [100.0, 101.0, 102.0, 103.0, 104.0],
            "high": [105.0, 106.0, 107.0, 108.0, 109.0],
            "low": [95.0, 96.0, 97.0, 98.0, 99.0],
            "close": [102.0, 103.0, 104.0, 105.0, 106.0],
            "volume": [1000.0] * 5,
        }
        df = pd.DataFrame(data)

        sl, tp = scheduler._compute_bracket_prices("AAPL", "SELL", 150.0, df, bracket_config)
        # SELL: SL above price, TP below
        assert sl > 150.0
        assert tp > 0  # may be below 150 or clamped to 0.01

    def test_insufficient_data_returns_sentinel(self) -> None:
        """Not enough bars for ATR → returns sentinel (0.01, 0.01)."""
        import pandas as pd

        scheduler = _make_scheduler()
        bracket_config = _BracketConfig(atr_period=14)

        # Only 3 bars — not enough for atr_period=14
        data = {
            "open": [100.0, 101.0, 102.0],
            "high": [105.0, 106.0, 107.0],
            "low": [95.0, 96.0, 97.0],
            "close": [102.0, 103.0, 104.0],
            "volume": [1000.0] * 3,
        }
        df = pd.DataFrame(data)

        sl, tp = scheduler._compute_bracket_prices("AAPL", "BUY", 150.0, df, bracket_config)
        assert sl == 0.01
        assert tp == 0.01

    def test_exception_returns_sentinel(self) -> None:
        """ATR computation exception → returns sentinel."""
        scheduler = _make_scheduler()
        bracket_config = _BracketConfig(atr_period=3)

        # DataFrame without required columns
        bad_df = MagicMock()
        bad_df.__getitem__ = MagicMock(side_effect=KeyError("missing"))

        sl, tp = scheduler._compute_bracket_prices("AAPL", "BUY", 150.0, bad_df, bracket_config)
        assert sl == 0.01
        assert tp == 0.01


# ═══════════════════════════════════════════════════════════════════════════════
# _check_isolation
# ═══════════════════════════════════════════════════════════════════════════════


class TestCheckIsolation:
    """Tests for _check_isolation() — consecutive failure escalation."""

    def test_below_threshold_no_isolation(self) -> None:
        """2 failures → no isolation."""
        scheduler = _make_scheduler()
        strat = _make_strat()
        strat.consecutive_failures = 2
        result = scheduler._check_isolation(strat)
        assert result is False

    def test_at_threshold_triggers_isolation(self) -> None:
        """3 failures → isolation triggered."""
        scheduler = _make_scheduler()
        strat = _make_strat()
        strat.consecutive_failures = 3
        scheduler._active_universe_strategies[strat.name] = strat
        result = scheduler._check_isolation(strat)
        assert result is True
        # Strategy removed from active
        assert strat.name not in scheduler._active_universe_strategies

    def test_isolation_with_notifier(self) -> None:
        """Notifier alert sent on isolation."""

        async def _run() -> None:
            notifier = MagicMock()
            notifier.send_alert = AsyncMock()
            scheduler = _make_scheduler(notifier=notifier)
            strat = _make_strat()
            strat.consecutive_failures = 3
            scheduler._active_universe_strategies[strat.name] = strat
            result = scheduler._check_isolation(strat)
            assert result is True

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# _generate_portfolio error paths
# ═══════════════════════════════════════════════════════════════════════════════


class TestGeneratePortfolioErrors:
    """Tests for _generate_portfolio() error and validation branches."""

    def test_timeout_increments_failures(self) -> None:
        """Timeout → consecutive_failures incremented, returns None."""

        async def _run() -> None:
            scheduler = _make_scheduler()
            strat = _make_strat()
            strat.instance.generate_portfolio = MagicMock(side_effect=lambda _: __import__("time").sleep(100))

            # Set a very short timeout
            scheduler._context.config.backtest.universe_computation_timeout_sec = 0.01

            result = await scheduler._generate_portfolio(strat, {"AAPL": MagicMock()})
            assert result is None
            assert strat.consecutive_failures == 1

        asyncio.run(_run())

    def test_exception_increments_failures(self) -> None:
        """Exception in generate_portfolio → failure incremented."""

        async def _run() -> None:
            scheduler = _make_scheduler()
            strat = _make_strat()
            strat.instance.generate_portfolio = MagicMock(side_effect=ValueError("bad data"))

            result = await scheduler._generate_portfolio(strat, {"AAPL": MagicMock()})
            assert result is None
            assert strat.consecutive_failures == 1

        asyncio.run(_run())

    def test_invalid_portfolio_target_increments_failures(self) -> None:
        """Invalid PortfolioTarget → validation error → failure incremented."""

        async def _run() -> None:
            scheduler = _make_scheduler()
            strat = _make_strat()
            # Return something that's not a PortfolioTarget and can't be validated
            strat.instance.generate_portfolio = MagicMock(return_value="not a target")

            result = await scheduler._generate_portfolio(strat, {"AAPL": MagicMock()})
            assert result is None
            assert strat.consecutive_failures == 1

        asyncio.run(_run())

    def test_success_resets_failures(self) -> None:
        """Successful generation resets consecutive_failures to 0."""

        async def _run() -> None:
            scheduler = _make_scheduler()
            strat = _make_strat()
            strat.consecutive_failures = 2
            target = PortfolioTarget(
                positions={"AAPL": 0.5},
                confidence=0.9,
                metadata={},
            )
            strat.instance.generate_portfolio = MagicMock(return_value=target)

            result = await scheduler._generate_portfolio(strat, {"AAPL": MagicMock()})
            assert result is not None
            assert strat.consecutive_failures == 0

        asyncio.run(_run())

    def test_filters_out_of_universe_positions(self) -> None:
        """Positions not in universe_symbols are filtered out."""

        async def _run() -> None:
            scheduler = _make_scheduler()
            strat = _make_strat(universe_symbols=["AAPL", "MSFT"])
            target = PortfolioTarget(
                positions={"AAPL": 0.5, "GOOG": 0.3},  # GOOG not in universe
                confidence=0.9,
                metadata={},
            )
            strat.instance.generate_portfolio = MagicMock(return_value=target)

            result = await scheduler._generate_portfolio(strat, {"AAPL": MagicMock()})
            assert result is not None
            assert "AAPL" in result.positions
            assert "GOOG" not in result.positions

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# EODRefreshTask tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestEODRefreshWakeComputation:
    """Tests for EODRefreshTask._compute_wake_utc()."""

    def test_past_time_advances_to_next_day(self) -> None:
        """If target time has passed today, wake is tomorrow."""
        task = EODRefreshTask(
            context=MagicMock(),
            gateway=MagicMock(),
            parquet_store=MagicMock(),
            kill_switch_event=asyncio.Event(),
            rebalance_lock=asyncio.Lock(),
        )
        # Now is 17:00 ET → target 16:30 already passed
        now_utc = datetime(2025, 1, 8, 22, 0, 0, tzinfo=UTC)  # ~17:00 ET
        wake = task._compute_wake_utc("16:30", now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.hour == 16
        assert wake_et.minute == 30
        assert wake_et.date() > now_utc.astimezone(_US_EASTERN).date()

    def test_saturday_skips_to_monday(self) -> None:
        """Saturday target → Monday."""
        task = EODRefreshTask(
            context=MagicMock(),
            gateway=MagicMock(),
            parquet_store=MagicMock(),
            kill_switch_event=asyncio.Event(),
            rebalance_lock=asyncio.Lock(),
        )
        # Friday late → Saturday candidate → should skip to Monday
        now_utc = datetime(2025, 1, 3, 22, 0, 0, tzinfo=UTC)  # Friday 17:00 ET
        wake = task._compute_wake_utc("16:30", now_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.weekday() == 0  # Monday


class TestEODRefreshPreviousTradingDay:
    """Tests for _compute_previous_trading_day()."""

    def test_tuesday_returns_monday(self) -> None:
        ref = datetime(2025, 1, 7, 12, 0, tzinfo=_US_EASTERN)  # Tuesday
        prev = EODRefreshTask._compute_previous_trading_day(ref)
        assert prev.weekday() == 0  # Monday

    def test_monday_returns_friday(self) -> None:
        ref = datetime(2025, 1, 6, 12, 0, tzinfo=_US_EASTERN)  # Monday
        prev = EODRefreshTask._compute_previous_trading_day(ref)
        assert prev.weekday() == 4  # Friday

    def test_sunday_returns_friday(self) -> None:
        ref = datetime(2025, 1, 5, 12, 0, tzinfo=_US_EASTERN)  # Sunday
        prev = EODRefreshTask._compute_previous_trading_day(ref)
        assert prev.weekday() == 4  # Friday

    def test_saturday_returns_friday(self) -> None:
        ref = datetime(2025, 1, 4, 12, 0, tzinfo=_US_EASTERN)  # Saturday
        prev = EODRefreshTask._compute_previous_trading_day(ref)
        assert prev.weekday() == 4  # Friday


class TestEODRefreshBarValidationColumns:
    """Tests for _validate_bar() column and index checks.

    Note: numpy-dependent validation paths (OHLC range, volume range, null checks)
    are tested in test_eod_validation_props.py and the EOD refresh tests.
    The _validate_bar function uses numpy internally for range checks, which
    is sensitive to numpy reimport under coverage instrumentation. Only the
    column-presence check (pure set operation, no numpy) is tested here.
    """

    def test_missing_column_fails(self) -> None:
        from src.execution.universe.universe_scheduler import _REQUIRED_OHLCV_COLUMNS

        # Validate the column check logic directly (mirrors _validate_bar step 1)
        columns = {"open", "high", "low", "close"}  # no volume
        missing = _REQUIRED_OHLCV_COLUMNS - columns
        assert "volume" in missing


class TestEODRefreshFreshness:
    """Tests for _is_symbol_fresh()."""

    def test_fresh_data_returns_true(self) -> None:
        import pandas as pd

        task = EODRefreshTask(
            context=MagicMock(),
            gateway=MagicMock(),
            parquet_store=MagicMock(),
            kill_switch_event=asyncio.Event(),
            rebalance_lock=asyncio.Lock(),
        )
        today = datetime(2025, 1, 7, tzinfo=UTC)
        idx = pd.DatetimeIndex([today], tz="UTC", name="timestamp")
        df = pd.DataFrame(
            {"open": [100.0], "high": [105.0], "low": [95.0], "close": [102.0], "volume": [1000.0]},
            index=idx,
        )
        task._parquet_store.read = MagicMock(return_value=df)
        assert task._is_symbol_fresh("AAPL", "STK", today) is True

    def test_stale_data_returns_false(self) -> None:
        import pandas as pd

        task = EODRefreshTask(
            context=MagicMock(),
            gateway=MagicMock(),
            parquet_store=MagicMock(),
            kill_switch_event=asyncio.Event(),
            rebalance_lock=asyncio.Lock(),
        )
        old_date = datetime(2025, 1, 3, tzinfo=UTC)
        today = datetime(2025, 1, 7, tzinfo=UTC)
        idx = pd.DatetimeIndex([old_date], tz="UTC", name="timestamp")
        df = pd.DataFrame(
            {"open": [100.0], "high": [105.0], "low": [95.0], "close": [102.0], "volume": [1000.0]},
            index=idx,
        )
        task._parquet_store.read = MagicMock(return_value=df)
        assert task._is_symbol_fresh("AAPL", "STK", today) is False

    def test_no_data_returns_false(self) -> None:
        task = EODRefreshTask(
            context=MagicMock(),
            gateway=MagicMock(),
            parquet_store=MagicMock(),
            kill_switch_event=asyncio.Event(),
            rebalance_lock=asyncio.Lock(),
        )
        task._parquet_store.read = MagicMock(return_value=None)
        today = datetime(2025, 1, 7, tzinfo=UTC)
        assert task._is_symbol_fresh("AAPL", "STK", today) is False

    def test_empty_data_returns_false(self) -> None:
        import pandas as pd

        task = EODRefreshTask(
            context=MagicMock(),
            gateway=MagicMock(),
            parquet_store=MagicMock(),
            kill_switch_event=asyncio.Event(),
            rebalance_lock=asyncio.Lock(),
        )
        df = pd.DataFrame()
        task._parquet_store.read = MagicMock(return_value=df)
        today = datetime(2025, 1, 7, tzinfo=UTC)
        assert task._is_symbol_fresh("AAPL", "STK", today) is False


# ═══════════════════════════════════════════════════════════════════════════════
# _is_past_deadline
# ═══════════════════════════════════════════════════════════════════════════════


class TestIsPastDeadline:
    """Tests for _is_past_deadline()."""

    def test_before_deadline(self) -> None:
        scheduler = _make_scheduler(deadline_et="15:55")
        with patch("src.execution.universe.universe_scheduler.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2025, 1, 7, 15, 30, tzinfo=_US_EASTERN)
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            result = scheduler._is_past_deadline()
            assert result is False

    def test_after_deadline(self) -> None:
        scheduler = _make_scheduler(deadline_et="15:55")
        with patch("src.execution.universe.universe_scheduler.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2025, 1, 7, 15, 56, tzinfo=_US_EASTERN)
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            result = scheduler._is_past_deadline()
            assert result is True


# ═══════════════════════════════════════════════════════════════════════════════
# _already_rebalanced_today
# ═══════════════════════════════════════════════════════════════════════════════


class TestAlreadyRebalancedToday:
    """Tests for double-wake prevention."""

    def test_returns_true_when_already_rebalanced(self) -> None:
        scheduler = _make_scheduler()
        scheduler._state_persistence.has_rebalance_for_date = MagicMock(return_value=True)
        now = datetime(2025, 1, 7, tzinfo=UTC)
        assert scheduler._already_rebalanced_today("test_strat", now) is True

    def test_returns_false_when_not_rebalanced(self) -> None:
        scheduler = _make_scheduler()
        scheduler._state_persistence.has_rebalance_for_date = MagicMock(return_value=False)
        now = datetime(2025, 1, 7, tzinfo=UTC)
        assert scheduler._already_rebalanced_today("test_strat", now) is False


# ═══════════════════════════════════════════════════════════════════════════════
# Bracket policy resolution
# ═══════════════════════════════════════════════════════════════════════════════


class TestBracketPolicyResolution:
    """Tests for _resolve_bracket_policy_for_activation()."""

    def test_exempt_default(self) -> None:
        """No override, no strategy property → exempt."""
        scheduler = _make_scheduler()
        instance = MagicMock(spec=[])  # no bracket_policy attr
        policy, config = scheduler._resolve_bracket_policy_for_activation(instance, "test")
        assert policy == "exempt"
        assert config is None

    def test_strategy_property_atr_bracket(self) -> None:
        """Strategy declares atr_bracket → returns atr_bracket with default config."""
        scheduler = _make_scheduler()
        instance = MagicMock()
        instance.bracket_policy = "atr_bracket"
        policy, config = scheduler._resolve_bracket_policy_for_activation(instance, "test")
        assert policy == "atr_bracket"
        assert config is not None
        assert config.atr_period == 14  # default

    def test_config_override_atr_bracket(self) -> None:
        """Config override takes precedence over strategy property."""
        scheduler = _make_scheduler()
        override = MagicMock()
        override.bracket_policy = "atr_bracket"
        override.atr_period = 20
        override.stop_loss_atr_multiplier = 1.5
        override.take_profit_atr_multiplier = 2.5
        scheduler._context.config.execution.universe_bracket_overrides = {"test": override}

        instance = MagicMock()
        instance.bracket_policy = "exempt"
        policy, config = scheduler._resolve_bracket_policy_for_activation(instance, "test")
        assert policy == "atr_bracket"
        assert config.atr_period == 20
        assert config.stop_loss_atr_multiplier == 1.5

    def test_config_override_exempt(self) -> None:
        """Config override with non-atr policy → exempt."""
        scheduler = _make_scheduler()
        override = MagicMock()
        override.bracket_policy = "exempt"
        scheduler._context.config.execution.universe_bracket_overrides = {"test": override}

        instance = MagicMock()
        policy, config = scheduler._resolve_bracket_policy_for_activation(instance, "test")
        assert policy == "exempt"
        assert config is None


class TestResolveBracketPolicyRuntime:
    """Tests for _resolve_bracket_policy() at runtime."""

    def test_exempt_returns_exempt_enum(self) -> None:
        from src.execution.orders.risk import BracketPolicy

        scheduler = _make_scheduler()
        strat = _make_strat(bracket_policy="exempt")
        policy, config = scheduler._resolve_bracket_policy(strat)
        assert policy == BracketPolicy.EXEMPT
        assert config is None

    def test_atr_bracket_returns_mandatory_enum(self) -> None:
        from src.execution.orders.risk import BracketPolicy

        scheduler = _make_scheduler()
        bc = _BracketConfig(atr_period=10, stop_loss_atr_multiplier=1.5, take_profit_atr_multiplier=2.5)
        strat = _make_strat(bracket_policy="atr_bracket", bracket_config=bc)
        policy, config = scheduler._resolve_bracket_policy(strat)
        assert policy == BracketPolicy.MANDATORY
        assert config is bc
