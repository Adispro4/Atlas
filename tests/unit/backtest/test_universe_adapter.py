"""Unit and property tests for UniverseBacktestAdapter and UniverseBacktestResult (Feature 8.1)."""

from __future__ import annotations

import math
from typing import ClassVar
from unittest.mock import MagicMock

import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.universe_adapter import (
    ANNUALIZATION_FACTORS,
    UniverseBacktestAdapter,
    UniverseBacktestResult,
    apply_slippage,
    compute_annualized_turnover,
    compute_split_boundary,
    compute_turnover,
)
from src.strategy.models import PortfolioTarget


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_valid_result(**overrides: object) -> dict[str, object]:
    """Build a valid UniverseBacktestResult kwargs dict with sane defaults."""
    defaults: dict[str, object] = {
        "strategy_name": "test_strat",
        "universe_name": "sp500",
        "rebalance_frequency": "monthly",
        "sec_type": "STK",
        "bar_size": "1 day",
        "start_date": "2023-01-01",
        "end_date": "2023-12-31",
        "initial_capital": 100_000.0,
        "is_metrics": {"sharpe": 1.5},
        "oos_metrics": {"sharpe": 1.0},
        "turnover_metrics": {"mean_turnover": 0.1, "annualized_turnover": 1.2},
        "equity_curve_is": [100_000.0, 101_000.0],
        "equity_curve_oos": [101_000.0, 102_000.0],
        "rebalance_dates": ["2023-03-01", "2023-06-01"],
        "per_rebalance_turnover": [0.1, 0.15],
        "holdings_per_rebalance": [10, 12],
        "symbols_traded": 15,
        "source_hash": "a" * 64,
        "timeout_exceeded_rebalances": 0,
    }
    defaults.update(overrides)
    return defaults


# ---------------------------------------------------------------------------
# Property 6: Turnover of Identical Portfolios Is Zero
# Feature: universe-strategy-backtest-adapter, Property 6: Turnover of identical portfolios is zero
# ---------------------------------------------------------------------------


@st.composite
def weight_vector(draw: st.DrawFn) -> dict[str, float]:
    """Generate a weight vector with 0-10 symbols summing to <= 1.0."""
    n = draw(st.integers(min_value=0, max_value=10))
    if n == 0:
        return {}
    symbols = [f"SYM_{i}" for i in range(n)]
    max_w = 1.0 / max(n, 1)
    weights = draw(
        st.lists(
            st.floats(min_value=0.0, max_value=max_w, allow_nan=False, allow_infinity=False),
            min_size=n,
            max_size=n,
        )
    )
    return dict(zip(symbols, weights, strict=True))


@given(weights=weight_vector())
@settings(max_examples=200)
def test_property_6_identical_weights_zero_turnover(weights: dict[str, float]) -> None:
    """Identical old and new weight vectors produce zero turnover."""
    assert compute_turnover(weights, weights) == 0.0


@given(old=weight_vector(), new=weight_vector())
@settings(max_examples=200)
def test_property_6_turnover_in_zero_one(old: dict[str, float], new: dict[str, float]) -> None:
    """Turnover is always in [0.0, 1.0] for valid weight vectors."""
    t = compute_turnover(old, new)
    assert 0.0 <= t <= 1.0 + 1e-9


def test_property_6_full_rotation() -> None:
    """Swapping from A=100% to B=100% gives turnover=1.0."""
    old = {"A": 1.0}
    new = {"B": 1.0}
    assert math.isclose(compute_turnover(old, new), 1.0)


def test_property_6_partial_rebalance() -> None:
    """Shifting 10% from A to B gives turnover=0.1."""
    old = {"A": 0.5, "B": 0.3}
    new = {"A": 0.4, "B": 0.4}
    assert math.isclose(compute_turnover(old, new), 0.1)


# ---------------------------------------------------------------------------
# Property 7: Annualized Turnover Scaling
# Feature: universe-strategy-backtest-adapter, Property 7: Annualized turnover scaling
# ---------------------------------------------------------------------------


@given(
    mean_to=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    frequency=st.sampled_from(["daily", "weekly", "monthly"]),
)
@settings(max_examples=200)
def test_property_7_annualized_turnover_scaling(mean_to: float, frequency: str) -> None:
    """Annualized turnover = mean * factor (252/52/12)."""
    expected = mean_to * ANNUALIZATION_FACTORS[frequency]
    result = compute_annualized_turnover(mean_to, frequency)
    assert math.isclose(result, expected, rel_tol=1e-12)


def test_property_7_daily_factor() -> None:
    assert ANNUALIZATION_FACTORS["daily"] == 252


def test_property_7_weekly_factor() -> None:
    assert ANNUALIZATION_FACTORS["weekly"] == 52


def test_property_7_monthly_factor() -> None:
    assert ANNUALIZATION_FACTORS["monthly"] == 12


# ---------------------------------------------------------------------------
# Property 8: Slippage Is Adverse
# Feature: universe-strategy-backtest-adapter, Property 8: Slippage is adverse
# ---------------------------------------------------------------------------


@given(
    open_price=st.floats(min_value=0.01, max_value=10_000.0, allow_nan=False, allow_infinity=False),
    bps=st.integers(min_value=1, max_value=100),
)
@settings(max_examples=200)
def test_property_8_buy_slippage_is_adverse(open_price: float, bps: int) -> None:
    """BUY fill price > open price when slippage > 0."""
    fill = apply_slippage(open_price, bps, is_buy=True)
    assert fill > open_price


@given(
    open_price=st.floats(min_value=0.01, max_value=10_000.0, allow_nan=False, allow_infinity=False),
    bps=st.integers(min_value=1, max_value=100),
)
@settings(max_examples=200)
def test_property_8_sell_slippage_is_adverse(open_price: float, bps: int) -> None:
    """SELL fill price < open price when slippage > 0."""
    fill = apply_slippage(open_price, bps, is_buy=False)
    assert fill < open_price


@given(
    open_price=st.floats(min_value=0.01, max_value=10_000.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=100)
def test_property_8_zero_slippage_exact(open_price: float) -> None:
    """Zero slippage gives fill price == open price."""
    assert apply_slippage(open_price, 0, is_buy=True) == open_price
    assert apply_slippage(open_price, 0, is_buy=False) == open_price


# ---------------------------------------------------------------------------
# Property 9: IS/OOS Split Boundary Is Deterministic
# Feature: universe-strategy-backtest-adapter, Property 9: IS/OOS split boundary is deterministic
# ---------------------------------------------------------------------------


@given(
    n=st.integers(min_value=2, max_value=1000),
    ratio=st.floats(min_value=0.01, max_value=0.99, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=200)
def test_property_9_split_boundary_formula(n: int, ratio: float) -> None:
    """Boundary = floor(n * (1 - ratio))."""
    boundary = compute_split_boundary(n, ratio)
    expected = int(n * (1.0 - ratio))
    assert boundary == expected
    # Boundary is in valid range [0, n)
    assert 0 <= boundary < n


def test_property_9_typical_split() -> None:
    """70/30 split on 100 dates -> boundary = 70."""
    assert compute_split_boundary(100, 0.3) == 70


def test_property_9_extreme_ratios() -> None:
    """Near-boundary ratios produce expected splits."""
    assert compute_split_boundary(10, 0.1) == 9  # int(10 * 0.9) = 9
    assert compute_split_boundary(10, 0.9) == 0  # int(10 * 0.1) = 0 (float precision)
    assert compute_split_boundary(10, 0.5) == 5  # int(10 * 0.5) = 5


# ---------------------------------------------------------------------------
# Property 12: Result Model List Length Consistency
# Feature: universe-strategy-backtest-adapter, Property 12: Result model list length consistency
# ---------------------------------------------------------------------------


@given(n=st.integers(min_value=1, max_value=50))
@settings(max_examples=50)
def test_property_12_matched_lengths_accepted(n: int) -> None:
    """Matched-length lists pass validation."""
    kwargs = _make_valid_result(
        rebalance_dates=[f"2023-{(i % 12) + 1:02d}-01" for i in range(n)],
        per_rebalance_turnover=[0.1] * n,
        holdings_per_rebalance=[10] * n,
    )
    result = UniverseBacktestResult(**kwargs)
    assert len(result.rebalance_dates) == n
    assert len(result.per_rebalance_turnover) == n
    assert len(result.holdings_per_rebalance) == n


def test_property_12_turnover_length_mismatch_rejected() -> None:
    """Mismatched per_rebalance_turnover length raises ValidationError."""
    kwargs = _make_valid_result(
        rebalance_dates=["2023-01-01", "2023-02-01"],
        per_rebalance_turnover=[0.1],  # Wrong length
        holdings_per_rebalance=[10, 12],
    )
    with pytest.raises(ValidationError):
        UniverseBacktestResult(**kwargs)


def test_property_12_holdings_length_mismatch_rejected() -> None:
    """Mismatched holdings_per_rebalance length raises ValidationError."""
    kwargs = _make_valid_result(
        rebalance_dates=["2023-01-01", "2023-02-01"],
        per_rebalance_turnover=[0.1, 0.2],
        holdings_per_rebalance=[10],  # Wrong length
    )
    with pytest.raises(ValidationError):
        UniverseBacktestResult(**kwargs)


def test_property_12_empty_rebalance_dates_accepted() -> None:
    """Empty rebalance_dates with matched empty lists is valid."""
    kwargs = _make_valid_result(
        rebalance_dates=[],
        per_rebalance_turnover=[],
        holdings_per_rebalance=[],
    )
    result = UniverseBacktestResult(**kwargs)
    assert len(result.rebalance_dates) == 0


# ---------------------------------------------------------------------------
# UniverseBacktestResult basic tests
# ---------------------------------------------------------------------------


def test_result_model_frozen() -> None:
    """UniverseBacktestResult is frozen."""
    result = UniverseBacktestResult(**_make_valid_result())
    with pytest.raises(ValidationError):
        result.strategy_name = "other"  # type: ignore[misc]


def test_result_model_valid_construction() -> None:
    """Valid kwargs construct successfully."""
    result = UniverseBacktestResult(**_make_valid_result())
    assert result.strategy_name == "test_strat"
    assert result.universe_name == "sp500"
    assert result.initial_capital == 100_000.0


def test_result_model_invalid_strategy_name_rejected() -> None:
    """Strategy name not matching pattern is rejected."""
    with pytest.raises(ValidationError):
        UniverseBacktestResult(**_make_valid_result(strategy_name="INVALID"))


def test_result_model_negative_capital_rejected() -> None:
    """Negative initial_capital is rejected."""
    with pytest.raises(ValidationError):
        UniverseBacktestResult(**_make_valid_result(initial_capital=-1.0))


# ---------------------------------------------------------------------------
# T2-3: Focused simulation integration test (controlled data, exact values)
# ---------------------------------------------------------------------------


class _StubUniverseStrategy:
    """Minimal concrete universe strategy for simulation tests."""

    def __init__(self, target_weights: dict[str, float]) -> None:
        self._target_weights = target_weights
        self._parameters: dict[str, float] = {}

    @property
    def name(self) -> str:
        return "test_sim"

    @property
    def universe_symbols(self) -> list[str]:
        return sorted(self._target_weights.keys())

    @property
    def rebalance_frequency(self) -> str:
        return "weekly"

    @property
    def min_warmup_bars(self) -> int:
        return 1

    @property
    def parameters(self) -> dict[str, float]:
        return dict(self._parameters)

    def generate_portfolio(self, universe_data: dict) -> PortfolioTarget:
        return PortfolioTarget(
            positions=self._target_weights,
            confidence=0.9,
            metadata={},
        )

    def on_fill(self, fill_event: dict) -> None:
        pass


def _build_daily_df(dates: list[str], prices: list[float]) -> pd.DataFrame:
    """Build a minimal daily OHLCV DataFrame for testing."""
    idx = pd.DatetimeIndex([pd.Timestamp(d, tz="UTC") for d in dates])
    return pd.DataFrame(
        {
            "open": prices,
            "high": [p * 1.01 for p in prices],
            "low": [p * 0.99 for p in prices],
            "close": prices,
            "volume": [1000.0] * len(prices),
        },
        index=idx,
    )


class TestSimulationIntegration:
    """Integration test exercising the full run() → _run_simulation() → _assemble_result() path.

    Uses a controlled 3-symbol, 10-trading-day dataset with a weekly rebalance
    strategy that allocates fixed weights.  Verifies equity curve, turnover,
    cost deductions, and IS/OOS split at exact values.
    """

    # 10 trading days: Mon 2024-01-08 through Fri 2024-01-19
    DATES: ClassVar[list[str]] = [
        "2024-01-08",  # Mon (W1)
        "2024-01-09",
        "2024-01-10",
        "2024-01-11",
        "2024-01-12",  # Fri
        "2024-01-15",  # Mon (W2)
        "2024-01-16",
        "2024-01-17",
        "2024-01-18",
        "2024-01-19",  # Fri
    ]

    def _make_adapter(self):
        """Build an adapter with a mock store, config, and metrics calculator."""
        from datetime import date

        # Prices: each symbol has flat prices (simplifies verification)
        # AAA = $100, BBB = $50, CCC = $200
        data = {
            "AAA": _build_daily_df(self.DATES, [100.0] * 10),
            "BBB": _build_daily_df(self.DATES, [50.0] * 10),
            "CCC": _build_daily_df(self.DATES, [200.0] * 10),
        }

        store = MagicMock()
        store.read.side_effect = lambda sym, sec, bar: data.get(sym)

        config = MagicMock()
        config.backtest.oos_split_ratio = 0.5
        config.backtest.default_slippage_bps = 0  # zero slippage for exact math
        config.backtest.universe_computation_timeout_sec = None  # no timeout
        config.backtest.transaction_costs = MagicMock()
        config.backtest.transaction_costs.equities = None  # no per-share cost

        metrics = MagicMock()
        metrics.compute_all.return_value = {"sharpe": 1.0, "max_drawdown": -0.05}

        adapter = UniverseBacktestAdapter(
            parquet_store=store,
            config=config,
            metrics_calculator=metrics,
        )

        return adapter, data, metrics, date(2024, 1, 8), date(2024, 1, 19)

    def test_equity_curve_length_matches_trading_days(self) -> None:
        """Equity curve has one entry per trading day."""
        adapter, _, _, start, end = self._make_adapter()
        strategy = _StubUniverseStrategy({"AAA": 0.5, "BBB": 0.3})

        result = adapter.run(strategy, "STK", start, end, initial_capital=100_000.0)

        # 10 trading days → 10 equity values (IS + OOS combined)
        total_len = len(result.equity_curve_is) + len(result.equity_curve_oos)
        assert total_len == 10

    def test_rebalance_dates_are_mondays(self) -> None:
        """Weekly rebalance dates should fall on Mondays."""
        adapter, _, _, start, end = self._make_adapter()
        strategy = _StubUniverseStrategy({"AAA": 0.5, "BBB": 0.3})

        result = adapter.run(strategy, "STK", start, end, initial_capital=100_000.0)

        # Two Mondays in range: 2024-01-08 and 2024-01-15
        # But last rebalance may be dropped if no t+1 exists -- 2024-01-15 has
        # t+1 = 2024-01-16, so both should be present.
        assert len(result.rebalance_dates) == 2
        for d in result.rebalance_dates:
            import datetime

            parsed = datetime.date.fromisoformat(d)
            assert parsed.weekday() == 0, f"{d} is not a Monday"

    def test_turnover_first_rebalance_from_cash(self) -> None:
        """First rebalance from 100% cash should have turnover = sum(weights)/2."""
        adapter, _, _, start, end = self._make_adapter()
        strategy = _StubUniverseStrategy({"AAA": 0.5, "BBB": 0.3})

        result = adapter.run(strategy, "STK", start, end, initial_capital=100_000.0)

        # From cash (all old_weights=0) to {AAA:0.5, BBB:0.3}:
        # turnover = sum(|0.5-0| + |0.3-0|) / 2 = 0.4
        assert len(result.per_rebalance_turnover) >= 1
        assert abs(result.per_rebalance_turnover[0] - 0.4) < 1e-9

    def test_zero_slippage_preserves_capital(self) -> None:
        """With zero slippage and zero costs on flat prices, equity stays constant."""
        adapter, _, _, start, end = self._make_adapter()
        strategy = _StubUniverseStrategy({"AAA": 0.5, "BBB": 0.3})

        result = adapter.run(strategy, "STK", start, end, initial_capital=100_000.0)

        # With flat prices, zero slippage, zero transaction costs:
        # all equity values should be exactly 100,000
        all_eq = result.equity_curve_is + result.equity_curve_oos
        for i, eq in enumerate(all_eq):
            assert abs(eq - 100_000.0) < 0.01, f"Day {i}: equity={eq}, expected 100000.0"

    def test_symbols_traded_count(self) -> None:
        """symbols_traded reflects the number of distinct symbols with non-zero target."""
        adapter, _, _, start, end = self._make_adapter()
        strategy = _StubUniverseStrategy({"AAA": 0.5, "BBB": 0.3})

        result = adapter.run(strategy, "STK", start, end, initial_capital=100_000.0)

        assert result.symbols_traded == 2  # AAA, BBB (CCC has weight 0 — not in targets)

    def test_is_oos_split_date_aligned(self) -> None:
        """IS/OOS split should align to the boundary rebalance date, not a percentage."""
        adapter, _, _, start, end = self._make_adapter()
        strategy = _StubUniverseStrategy({"AAA": 0.5, "BBB": 0.3})

        result = adapter.run(strategy, "STK", start, end, initial_capital=100_000.0)

        # 2 rebalance dates with 0.5 OOS ratio → boundary = floor(2 * 0.5) = 1
        # Boundary rebalance date is rebalance_dates[1] = "2024-01-15" (Mon W2)
        # Trading day index of 2024-01-15 is 5 (0-indexed)
        # So IS = equity_curve[:5], OOS = equity_curve[5:]
        assert len(result.equity_curve_is) == 5
        assert len(result.equity_curve_oos) == 5

    def test_metrics_called_with_correct_bar_duration(self) -> None:
        """MetricsCalculator.compute_all receives bar_duration_minutes=390.0 (full RTH day)."""
        adapter, _, metrics, start, end = self._make_adapter()
        strategy = _StubUniverseStrategy({"AAA": 0.5})

        adapter.run(strategy, "STK", start, end, initial_capital=100_000.0)

        # compute_all called twice (IS + OOS)
        assert metrics.compute_all.call_count == 2
        for call in metrics.compute_all.call_args_list:
            assert call.kwargs.get("bar_duration_minutes") == 390.0

    def test_abort_guard_uses_total_rebalance_count(self) -> None:
        """50% abort guard should use total planned rebalances, not executed count."""
        from datetime import date

        # 20 trading days → 4 weekly rebalance dates
        dates = [f"2024-01-{d:02d}" for d in range(8, 28) if date(2024, 1, d).weekday() < 5]
        data = {"AAA": _build_daily_df(dates, [100.0] * len(dates))}

        store = MagicMock()
        store.read.side_effect = lambda sym, sec, bar: data.get(sym)
        config = MagicMock()
        config.backtest.oos_split_ratio = 0.3
        config.backtest.default_slippage_bps = 0
        config.backtest.universe_computation_timeout_sec = None
        config.backtest.transaction_costs = MagicMock()
        config.backtest.transaction_costs.equities = None
        metrics = MagicMock()
        metrics.compute_all.return_value = {"sharpe": 1.0}

        adapter = UniverseBacktestAdapter(parquet_store=store, config=config, metrics_calculator=metrics)

        # Strategy that fails on the first call but succeeds afterward
        call_count = {"n": 0}

        class _FailOnceStrategy:
            _parameters: ClassVar[dict[str, float]] = {}

            @property
            def name(self) -> str:
                return "fail_once"

            @property
            def universe_symbols(self) -> list[str]:
                return ["AAA"]

            @property
            def rebalance_frequency(self) -> str:
                return "weekly"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            @property
            def parameters(self) -> dict:
                return {}

            def generate_portfolio(self, universe_data: dict) -> PortfolioTarget:
                call_count["n"] += 1
                if call_count["n"] == 1:
                    msg = "Simulated failure"
                    raise RuntimeError(msg)
                return PortfolioTarget(positions={"AAA": 0.5}, confidence=0.8, metadata={})

            def on_fill(self, fill_event: dict) -> None:
                pass

        strat = _FailOnceStrategy()
        result = adapter.run(strat, "STK", date(2024, 1, 8), date(2024, 1, 26), initial_capital=100_000.0)

        # With old code (abort if exception_count > floor(executed_count * 0.5)):
        #   After rebalance 1: exception=1, executed=1, floor(1*0.5)=0 → 1>0 → ABORT
        # With new code (abort if exception_count > floor(total_rebalance_count * 0.5)):
        #   total_rebalance_count >= 2, floor(2*0.5)=1 → 1>1 is False → continues
        # If we get a result with executed rebalances > 1, the fix is working.
        assert len(result.rebalance_dates) >= 2, "Simulation should not have aborted on 1 early failure"


def test_a_target_with_entry_stop_prices_ends_the_run_with_an_error() -> None:
    """R19: the adapter cannot wait for a level, and must not buy without one."""

    class Breakout(_StubUniverseStrategy):
        def generate_portfolio(self, universe_data: dict) -> PortfolioTarget:
            return PortfolioTarget(
                positions=self._target_weights, confidence=0.9, metadata={}, entry_stop_prices={"AAA": 101.0}
            )

    adapter, _, _, start, end = TestSimulationIntegration()._make_adapter()

    with pytest.raises(ValueError, match=r"'test_sim'.*research\.py strategy-backtest"):
        adapter.run(Breakout({"AAA": 0.5}), "STK", start, end)
