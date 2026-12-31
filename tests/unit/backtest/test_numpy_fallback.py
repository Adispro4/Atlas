"""Property tests for slippage, commission, and portfolio simulation.

Validates: Requirements 6.1, 6.2, 6.4, 6.5
Properties tested:
- Property 9: Slippage Computation Correctness
- Property 10: Commission Bounds Enforcement
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest._numpy_fallback import (
    _apply_slippage,
    _compute_commission,
)
from src.backtest._numpy_fallback import (
    simulate_portfolio as simulate_next_open_portfolio,
)


def simulate_portfolio(
    close: np.ndarray,
    entries: np.ndarray,
    exits: np.ndarray,
    short_entries: np.ndarray | None = None,
    short_exits: np.ndarray | None = None,
    **kwargs: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The engine, for accounting tests that name the price at which each order fills.

    A flag on bar i here means "an order fills at close[i]". The engine fills at
    the open of the bar after a signal, so it gets one bar in front, every open
    equal to the price of its bar, and each signal one bar before its fill. The
    added bar is cut from the results. The fill rules themselves are tested in
    ``test_sweep_fills.py``.
    """

    def before_fill(signals: np.ndarray) -> np.ndarray:
        return np.concatenate([signals, np.zeros_like(signals[:1])])

    prices = np.concatenate([close[:1], close])
    equity, pnls, records = simulate_next_open_portfolio(
        prices,
        before_fill(entries),
        before_fill(exits),
        short_entries=before_fill(short_entries) if short_entries is not None else None,
        short_exits=before_fill(short_exits) if short_exits is not None else None,
        open_prices=prices,
        **kwargs,
    )
    records["entry_bar"] -= 1
    records["exit_bar"] -= 1
    return equity[1:], pnls, records


# ── Property 9: Slippage Computation Correctness ──────────────────────────────


class TestSlippage:
    def test_buy_slippage_increases_price(self) -> None:
        result = _apply_slippage(100.0, "BUY", 10.0)
        assert result == pytest.approx(100.1)

    def test_sell_slippage_decreases_price(self) -> None:
        result = _apply_slippage(100.0, "SELL", 10.0)
        assert result == pytest.approx(99.9)

    def test_zero_bps_no_change(self) -> None:
        assert _apply_slippage(50.0, "BUY", 0.0) == pytest.approx(50.0)
        assert _apply_slippage(50.0, "SELL", 0.0) == pytest.approx(50.0)

    @given(
        price=st.floats(min_value=0.01, max_value=10000.0, allow_nan=False, allow_infinity=False),
        bps=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=200)
    def test_property_buy_always_greater_or_equal(self, price: float, bps: float) -> None:
        """BUY slippage always produces a price >= original."""
        result = _apply_slippage(price, "BUY", bps)
        assert result >= price - 1e-12

    @given(
        price=st.floats(min_value=0.01, max_value=10000.0, allow_nan=False, allow_infinity=False),
        bps=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=200)
    def test_property_sell_always_less_or_equal(self, price: float, bps: float) -> None:
        """SELL slippage always produces a price <= original."""
        result = _apply_slippage(price, "SELL", bps)
        assert result <= price + 1e-12

    @given(
        price=st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
        bps=st.floats(min_value=0.1, max_value=50.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=100)
    def test_property_buy_formula_exact(self, price: float, bps: float) -> None:
        """BUY = price * (1 + bps/10000)."""
        expected = price * (1.0 + bps / 10_000.0)
        result = _apply_slippage(price, "BUY", bps)
        assert math.isclose(result, expected, rel_tol=1e-12)


# ── Property 10: Commission Bounds Enforcement ────────────────────────────────


class TestCommission:
    def test_minimum_floor_enforced(self) -> None:
        """A commission below the minimum is raised to it."""
        result = _compute_commission(trade_value=1000.0, shares=1.0, rate=0.001, minimum=1.0, maximum_pct=0.5)
        assert result == 1.0

    def test_maximum_goes_before_minimum(self) -> None:
        """A very small order pays the maximum share of its value, as CommissionRule does."""
        result = _compute_commission(trade_value=100.0, shares=1.0, rate=0.001, minimum=1.0, maximum_pct=0.5)
        assert result == 0.5

    def test_maximum_cap_enforced(self) -> None:
        """Commission never exceeds trade_value * maximum_pct / 100."""
        result = _compute_commission(trade_value=100.0, shares=1000.0, rate=1.0, minimum=0.01, maximum_pct=0.5)
        assert result == pytest.approx(0.5)

    def test_normal_commission(self) -> None:
        """When between min and max, commission = shares * rate."""
        result = _compute_commission(trade_value=10000.0, shares=100.0, rate=0.005, minimum=1.0, maximum_pct=0.5)
        assert result == pytest.approx(1.0)  # max(1.0, min(0.5, 50.0)) = 1.0? No...
        # shares * rate = 100 * 0.005 = 0.5
        # cap = 10000 * 0.5 / 100 = 50.0
        # capped = min(0.5, 50.0) = 0.5
        # result = max(1.0, 0.5) = 1.0
        assert result == 1.0

    @given(
        trade_value=st.floats(min_value=1.0, max_value=100000.0, allow_nan=False, allow_infinity=False),
        shares=st.floats(min_value=1.0, max_value=10000.0, allow_nan=False, allow_infinity=False),
        rate=st.floats(min_value=0.001, max_value=1.0, allow_nan=False, allow_infinity=False),
        minimum=st.floats(min_value=0.01, max_value=10.0, allow_nan=False, allow_infinity=False),
        maximum_pct=st.floats(min_value=0.1, max_value=5.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=200)
    def test_property_commission_within_bounds(
        self,
        trade_value: float,
        shares: float,
        rate: float,
        minimum: float,
        maximum_pct: float,
    ) -> None:
        """Commission is at most the maximum, and at least the minimum where the maximum allows it."""
        result = _compute_commission(trade_value, shares, rate, minimum, maximum_pct)
        cap = trade_value * maximum_pct / 100.0
        assert result >= min(minimum, cap) - 1e-12
        assert result <= cap + 1e-12


# ── Portfolio Simulation Tests ────────────────────────────────────────────────


class TestSimulatePortfolio:
    def test_no_entries_equity_stays_flat(self) -> None:
        close = np.linspace(100.0, 110.0, 20)
        entries = np.zeros(20, dtype=np.bool_)
        exits = np.zeros(20, dtype=np.bool_)
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=2.0,
            commission_rate=0.005,
            commission_minimum=1.0,
            commission_maximum_pct=0.5,
            initial_capital=100_000.0,
        )
        assert len(equity) == 20
        assert all(eq == pytest.approx(100_000.0) for eq in equity)
        assert len(pnls) == 0

    def test_single_round_trip_produces_one_trade(self) -> None:
        close = np.array([100.0, 105.0, 110.0, 115.0, 120.0])
        entries = np.array([True, False, False, False, False])
        exits = np.array([False, False, False, False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        assert len(pnls) == 1
        assert pnls[0] > 0  # price went up

    def test_consecutive_entries_ignored(self) -> None:
        """Only first entry when flat is taken; subsequent entries while in position ignored."""
        close = np.array([100.0, 100.0, 100.0, 100.0, 100.0])
        entries = np.array([True, True, True, False, False])
        exits = np.array([False, False, False, False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # Only one round-trip trade should occur
        assert len(pnls) == 1

    def test_equity_curve_shape_matches_close(self) -> None:
        close = np.linspace(100.0, 110.0, 30)
        entries = np.zeros(30, dtype=np.bool_)
        exits = np.zeros(30, dtype=np.bool_)
        equity, _, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=2.0,
            commission_rate=0.005,
            commission_minimum=1.0,
            commission_maximum_pct=0.5,
        )
        assert equity.shape == close.shape

    def test_2d_input_produces_2d_equity(self) -> None:
        n_bars, n_combos = 20, 3
        close = np.tile(np.linspace(100.0, 110.0, n_bars).reshape(-1, 1), (1, n_combos))
        entries = np.zeros((n_bars, n_combos), dtype=np.bool_)
        exits = np.zeros((n_bars, n_combos), dtype=np.bool_)
        entries[0, :] = True
        exits[-1, :] = True
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
        )
        assert equity.shape == (n_bars, n_combos)

    def test_slippage_reduces_profit(self) -> None:
        """With slippage, profit should be less than without."""
        close = np.array([100.0, 110.0])
        entries = np.array([True, False])
        exits = np.array([False, True])

        _, pnls_no_slip, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
        )
        _, pnls_with_slip, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=20.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
        )
        assert pnls_with_slip[0] < pnls_no_slip[0]

    def test_commission_reduces_pnl(self) -> None:
        """Commission should reduce realized PnL."""
        close = np.array([100.0, 110.0])
        entries = np.array([True, False])
        exits = np.array([False, True])

        _, pnls_no_comm, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
        )
        _, pnls_with_comm, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.01,
            commission_minimum=1.0,
            commission_maximum_pct=0.5,
        )
        assert pnls_with_comm[0] < pnls_no_comm[0]


# ── Equity Value Validation (QA Fix) ─────────────────────────────────────────


class TestEquityValueCorrectness:
    """Validates equity curve values against first-principles calculation.

    These tests catch the previously-identified double-counting bug where
    cash was not deducted on position entry.
    """

    def test_entry_bar_equity_equals_position_value(self) -> None:
        """On entry bar with zero friction, equity = initial_capital (no free money)."""
        close = np.array([100.0, 100.0, 100.0])
        entries = np.array([True, False, False])
        exits = np.array([False, False, False])
        equity, _, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # With zero friction: buy 100 shares at 100, cash=0, equity = 100*100 = 10000
        assert equity[0] == pytest.approx(10_000.0)
        assert equity[1] == pytest.approx(10_000.0)
        assert equity[2] == pytest.approx(10_000.0)

    def test_equity_tracks_price_proportionally(self) -> None:
        """Equity should scale linearly with price while in position."""
        close = np.array([100.0, 120.0, 80.0])
        entries = np.array([True, False, False])
        exits = np.array([False, False, False])
        equity, _, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # 100 shares bought at 100, equity tracks price
        assert equity[0] == pytest.approx(10_000.0)
        assert equity[1] == pytest.approx(12_000.0)
        assert equity[2] == pytest.approx(8_000.0)

    def test_round_trip_zero_friction_expected_pnl(self) -> None:
        """Full round-trip: buy at 100, sell at 120, expect 20% gain."""
        close = np.array([100.0, 120.0])
        entries = np.array([True, False])
        exits = np.array([False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # Buy 100 shares at 100, sell at 120. PnL = (120-100)*100 = 2000
        assert equity[0] == pytest.approx(10_000.0)
        assert equity[1] == pytest.approx(12_000.0)
        assert len(pnls) == 1
        assert pnls[0] == pytest.approx(2_000.0)

    def test_round_trip_with_slippage_expected_values(self) -> None:
        """Slippage reduces both entry (worse fill) and exit (worse fill)."""
        close = np.array([100.0, 120.0])
        entries = np.array([True, False])
        exits = np.array([False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=10.0,  # 10 bps
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # Entry fill: 100 * (1 + 10/10000) = 100.10
        # Shares: 10000 / 100.10 ≈ 99.9001
        # Exit fill: 120 * (1 - 10/10000) = 119.88
        # PnL: (119.88 - 100.10) * 99.9001 ≈ 1976.02 (both commissions are 0)
        entry_fill = 100.0 * (1.0 + 10.0 / 10_000.0)
        shares = 10_000.0 / entry_fill
        exit_fill = 120.0 * (1.0 - 10.0 / 10_000.0)
        expected_pnl = (exit_fill - entry_fill) * shares
        assert pnls[0] == pytest.approx(expected_pnl, rel=1e-10)

    def test_commission_deducted_from_both_sides(self) -> None:
        """PnL includes entry AND exit commission."""
        close = np.array([100.0, 100.0])  # Flat price → profit from price is 0
        entries = np.array([True, False])
        exits = np.array([False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.005,
            commission_minimum=1.0,
            commission_maximum_pct=0.5,
            initial_capital=10_000.0,
        )
        # Entry: investable = 10000 - commission. Commission = max(1.0, min(shares*0.005, 10000*0.005))
        # At $100, commission on $10000 trade: max(1.0, min(10000/100 * 0.005, 10000*0.005)) = max(1.0, min(0.5, 50.0)) = 1.0
        # investable = 10000 - 1 = 9999, shares = 9999/100 = 99.99
        # Exit: proceeds = 99.99 * 100 = 9999, commission = max(1.0, min(99.99*0.005, 9999*0.005)) = max(1.0, 0.5) = 1.0
        # PnL = (100 - 100) * 99.99 - 1.0 - 1.0 = -2.0
        assert pnls[0] == pytest.approx(-2.0, rel=1e-6)
        # Final equity after exit = proceeds - exit_commission = 9999 - 1 = 9998
        assert equity[1] == pytest.approx(9998.0, rel=1e-6)


# ── Multi-Round-Trip Tests (QA Fix) ──────────────────────────────────────────


class TestMultiRoundTrip:
    """Validates cumulative accounting across multiple trades."""

    def test_two_round_trips_cumulative_pnl(self) -> None:
        """Two complete round-trips: verify PnL accumulates correctly."""
        close = np.array([100.0, 110.0, 110.0, 120.0])
        entries = np.array([True, False, True, False])
        exits = np.array([False, True, False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # Trade 1: buy at 100, sell at 110. Shares = 10000/100 = 100. PnL = 10*100 = 1000
        # After trade 1: cash = 100*110 = 11000
        # Trade 2: buy at 110, sell at 120. Shares = 11000/110 = 100. PnL = 10*100 = 1000
        # After trade 2: cash = 100*120 = 12000
        assert len(pnls) == 2
        assert pnls[0] == pytest.approx(1000.0)
        assert pnls[1] == pytest.approx(1000.0)
        assert equity[3] == pytest.approx(12_000.0)

    def test_three_trades_with_loss_in_middle(self) -> None:
        """Three trades: win, loss, win. Validates loss doesn't corrupt state."""
        close = np.array([100.0, 120.0, 120.0, 100.0, 100.0, 130.0])
        entries = np.array([True, False, True, False, True, False])
        exits = np.array([False, True, False, True, False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # Trade 1: buy 100@100, sell@120 → PnL = +2000, cash = 12000
        # Trade 2: buy 100@120, sell@100 → PnL = -2000*100/120... wait
        # Trade 2: shares = 12000/120 = 100, sell@100, PnL = (100-120)*100 = -2000, cash = 100*100 = 10000
        # Trade 3: buy 100@100, sell@130 → PnL = (130-100)*100 = 3000, cash = 100*130 = 13000
        assert len(pnls) == 3
        assert pnls[0] == pytest.approx(2000.0)
        assert pnls[1] == pytest.approx(-2000.0)
        assert pnls[2] == pytest.approx(3000.0)
        assert equity[-1] == pytest.approx(13_000.0)


# ── Unclosed Position Tests (QA Fix) ─────────────────────────────────────────


class TestUnclosedPosition:
    """Validates behavior when position is never closed (no exit signal)."""

    def test_unclosed_position_equity_tracks_price(self) -> None:
        """Position held to end of data: equity reflects mark-to-market."""
        close = np.array([100.0, 110.0, 120.0, 130.0])
        entries = np.array([True, False, False, False])
        exits = np.array([False, False, False, False])  # Never exit
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # 100 shares bought at 100, never sold
        assert len(pnls) == 0  # No completed trades
        assert equity[0] == pytest.approx(10_000.0)  # 100 shares * 100
        assert equity[1] == pytest.approx(11_000.0)  # 100 shares * 110
        assert equity[2] == pytest.approx(12_000.0)  # 100 shares * 120
        assert equity[3] == pytest.approx(13_000.0)  # 100 shares * 130

    def test_unclosed_position_with_commission(self) -> None:
        """Unclosed position: commission reduces investable capital."""
        close = np.array([100.0, 110.0])
        entries = np.array([True, False])
        exits = np.array([False, False])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.005,
            commission_minimum=1.0,
            commission_maximum_pct=0.5,
            initial_capital=10_000.0,
        )
        # Commission = max(1.0, min(shares*0.005, 10000*0.005)) = 1.0
        # investable = 10000 - 1 = 9999, shares = 9999/100 = 99.99
        # equity[0] = 0 + 99.99 * 100 = 9999
        # equity[1] = 0 + 99.99 * 110 = 10998.9
        assert len(pnls) == 0
        assert equity[0] == pytest.approx(9_999.0, rel=1e-6)
        assert equity[1] == pytest.approx(10_998.9, rel=1e-6)


# ── Trade Records Structured Array Tests (QA Gap Fix) ─────────────────────────


class TestTradeRecords:
    """Validates that trade_records structured array contains correct field values."""

    def test_single_trade_record_fields(self) -> None:
        """Known price sequence: verify entry_bar, exit_bar, duration, return_pct."""
        from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE

        close = np.array([100.0, 105.0, 110.0, 115.0, 120.0])
        entries = np.array([True, False, False, False, False])
        exits = np.array([False, False, False, False, True])
        equity, pnls, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        assert records.dtype == TRADE_RECORD_DTYPE
        assert len(records) == 1

        rec = records[0]
        assert rec["entry_bar"] == 0
        assert rec["exit_bar"] == 4
        assert rec["duration_bars"] == 4
        assert rec["entry_price"] == pytest.approx(100.0)
        assert rec["exit_price"] == pytest.approx(120.0)
        # PnL: (120-100) * 100 shares = 2000
        assert rec["pnl"] == pytest.approx(2000.0)
        # Return: 2000 / (100*100) * 100 = 20%
        assert rec["return_pct"] == pytest.approx(20.0)

    def test_multiple_trade_records(self) -> None:
        """Two round-trips: verify each record has correct bar indices and duration."""

        close = np.array([100.0, 110.0, 110.0, 100.0, 100.0, 120.0])
        entries = np.array([True, False, True, False, True, False])
        exits = np.array([False, True, False, True, False, True])
        _, _, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        assert len(records) == 3

        # Trade 1: entry bar 0, exit bar 1, duration 1
        assert records[0]["entry_bar"] == 0
        assert records[0]["exit_bar"] == 1
        assert records[0]["duration_bars"] == 1
        assert records[0]["pnl"] > 0  # 100 → 110

        # Trade 2: entry bar 2, exit bar 3, duration 1
        assert records[1]["entry_bar"] == 2
        assert records[1]["exit_bar"] == 3
        assert records[1]["duration_bars"] == 1
        assert records[1]["pnl"] < 0  # 110 → 100

        # Trade 3: entry bar 4, exit bar 5, duration 1
        assert records[2]["entry_bar"] == 4
        assert records[2]["exit_bar"] == 5
        assert records[2]["duration_bars"] == 1
        assert records[2]["pnl"] > 0  # 100 → 120

    def test_return_pct_with_commission(self) -> None:
        """Return percentage accounts for entry + exit commission in cost basis."""

        close = np.array([100.0, 100.0])  # flat price
        entries = np.array([True, False])
        exits = np.array([False, True])
        _, _, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.005,
            commission_minimum=1.0,
            commission_maximum_pct=0.5,
            initial_capital=10_000.0,
        )
        assert len(records) == 1
        # Flat price → PnL is negative (commission costs)
        assert records[0]["pnl"] < 0
        assert records[0]["return_pct"] < 0

    def test_no_trades_produces_empty_records(self) -> None:
        """No entry signals → empty structured array."""
        from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE

        close = np.array([100.0, 110.0, 120.0])
        entries = np.zeros(3, dtype=np.bool_)
        exits = np.zeros(3, dtype=np.bool_)
        _, _, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
        )
        assert records.dtype == TRADE_RECORD_DTYPE
        assert len(records) == 0

    def test_return_pct_with_slippage(self) -> None:
        """Return percentage reflects slippage-adjusted fill prices."""
        close = np.array([100.0, 120.0])
        entries = np.array([True, False])
        exits = np.array([False, True])
        _, _, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=10.0,  # 10 bps = 0.1%
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
        )
        # Entry fill: 100 * 1.001 = 100.10
        # Exit fill: 120 * 0.999 = 119.88
        # PnL per share: 119.88 - 100.10 = 19.78
        # Capital deployed: shares * 100.10 (no commission)
        # Return: (19.78 / 100.10) * 100 ≈ 19.76%
        entry_fill = 100.0 * 1.001
        exit_fill = 120.0 * 0.999
        expected_return_pct = ((exit_fill - entry_fill) / entry_fill) * 100.0
        assert records[0]["return_pct"] == pytest.approx(expected_return_pct, rel=1e-10)


# ── End-to-End Closed-Form Verification ───────────────────────────────────────


class TestClosedFormVerification:
    """Hand-calculated reference scenarios to benchmark simulation accuracy.

    Each test defines a price sequence, entry/exit signals, friction parameters,
    and computes EVERY intermediate value by hand to assert exact parity.
    This validates that the engine produces accurate returns and equity curves.
    """

    def test_full_scenario_two_trades_with_friction(self) -> None:
        """Complete 2-trade scenario with slippage AND commission, hand-verified.

        Price: [100, 110, 120, 120, 100, 130]
        Entries at bar 0 and bar 4, exits at bar 1 and bar 5.
        Slippage: 10 bps (0.1%). Commission: $0.005/share, $1.00 min, 0.5% max.
        Initial capital: $10,000.

        ── Trade 1 (bars 0→1) ──
        Entry fill: 100 * 1.001 = 100.10
        Entry commission: max(1.0, min((10000/100.10)*0.005, 10000*0.005)) = max(1.0, min(0.4995, 50.0)) = 1.0
        Investable: 10000 - 1.0 = 9999.0
        Shares: 9999.0 / 100.10 = 99.89010989...

        Equity bar 0: 0 + 99.8901... * 100 = 9989.0109... (mark-to-market at close=100)

        Exit fill: 110 * 0.999 = 109.89
        Proceeds: 99.8901... * 109.89 = 10977.924...
        Exit commission: max(1.0, min(99.8901...*0.005, 10977.924...*0.005)) = max(1.0, 0.4995) = 1.0
        PnL: (109.89 - 100.10) * 99.8901... - 1.0 - 1.0 = 9.79 * 99.8901... - 2.0 = 976.924... - 2.0 = 976.9243...

        PnL formula:
            qty      = 9999.0 / 100.10
            PnL      = (exit_fill - entry_fill) * qty - entry_comm - exit_comm
                     = (109.89 - 100.10) * qty - 1.0 - 1.0

        The exact decimal expansion is not written out here: the assertions
        below recompute every reference value in Python from the same inputs,
        so a hand-transcribed constant would only risk disagreeing with the
        formula it is meant to document.
        """

        close = np.array([100.0, 110.0, 120.0, 120.0, 100.0, 130.0])
        entries = np.array([True, False, False, False, True, False])
        exits = np.array([False, True, False, False, False, True])

        slippage_bps = 10.0
        comm_rate = 0.005
        comm_min = 1.0
        comm_max_pct = 0.5
        initial = 10_000.0

        # ── Hand-compute Trade 1 ──
        entry1_fill = 100.0 * (1.0 + 10.0 / 10_000.0)  # 100.10
        entry1_shares_ideal = initial / entry1_fill
        entry1_comm = max(comm_min, min(entry1_shares_ideal * comm_rate, initial * comm_max_pct / 100.0))
        investable1 = initial - entry1_comm
        qty1 = investable1 / entry1_fill

        exit1_fill = 110.0 * (1.0 - 10.0 / 10_000.0)  # 109.89
        proceeds1 = qty1 * exit1_fill
        exit1_comm = max(comm_min, min(qty1 * comm_rate, proceeds1 * comm_max_pct / 100.0))
        pnl1 = (exit1_fill - entry1_fill) * qty1 - entry1_comm - exit1_comm
        cash_after_trade1 = proceeds1 - exit1_comm

        # ── Hand-compute Trade 2 ──
        entry2_fill = 100.0 * (1.0 + 10.0 / 10_000.0)  # 100.10
        entry2_shares_ideal = cash_after_trade1 / entry2_fill
        entry2_comm = max(comm_min, min(entry2_shares_ideal * comm_rate, cash_after_trade1 * comm_max_pct / 100.0))
        investable2 = cash_after_trade1 - entry2_comm
        qty2 = investable2 / entry2_fill

        exit2_fill = 130.0 * (1.0 - 10.0 / 10_000.0)  # 129.87
        proceeds2 = qty2 * exit2_fill
        exit2_comm = max(comm_min, min(qty2 * comm_rate, proceeds2 * comm_max_pct / 100.0))
        pnl2 = (exit2_fill - entry2_fill) * qty2 - entry2_comm - exit2_comm
        cash_after_trade2 = proceeds2 - exit2_comm

        # ── Expected equity curve ──
        expected_equity = np.array(
            [
                0.0 + qty1 * 100.0,  # bar 0: in position, mark at 100
                cash_after_trade1,  # bar 1: exited, cash only
                cash_after_trade1,  # bar 2: flat
                cash_after_trade1,  # bar 3: flat
                0.0 + qty2 * 100.0,  # bar 4: entered again, mark at 100
                cash_after_trade2,  # bar 5: exited, cash only
            ]
        )

        # ── Run simulation ──
        equity, pnls, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=slippage_bps,
            commission_rate=comm_rate,
            commission_minimum=comm_min,
            commission_maximum_pct=comm_max_pct,
            initial_capital=initial,
        )

        # ── Assert exact parity ──
        assert len(pnls) == 2
        assert pnls[0] == pytest.approx(pnl1, rel=1e-10)
        assert pnls[1] == pytest.approx(pnl2, rel=1e-10)

        for i in range(6):
            assert equity[i] == pytest.approx(expected_equity[i], rel=1e-10), (
                f"Equity mismatch at bar {i}: got {equity[i]}, expected {expected_equity[i]}"
            )

        # ── Verify final cash matches ──
        assert equity[5] == pytest.approx(cash_after_trade2, rel=1e-10)

        # ── Verify total return is self-consistent ──
        # Deliberately NOT compared against (pnl1 + pnl2) / initial: trade 2
        # is sized from the capital compounded by trade 1, so the sum of the
        # two raw PnLs is not the equity-curve return. The equity curve's own
        # final/initial - 1 is the correct invariant.
        total_return = (equity[-1] - initial) / initial
        assert total_return == pytest.approx((cash_after_trade2 - initial) / initial, rel=1e-10)

        # ── Verify both PnLs are positive (price went up both times) ──
        assert pnl1 > 0
        assert pnl2 > 0

        # ── Verify trade records match ──
        assert records[0]["entry_bar"] == 0
        assert records[0]["exit_bar"] == 1
        assert records[0]["duration_bars"] == 1
        assert records[0]["pnl"] == pytest.approx(pnl1, rel=1e-10)
        assert records[1]["entry_bar"] == 4
        assert records[1]["exit_bar"] == 5
        assert records[1]["duration_bars"] == 1
        assert records[1]["pnl"] == pytest.approx(pnl2, rel=1e-10)

    def test_losing_trade_equity_never_negative(self) -> None:
        """Even with maximum friction, equity stays non-negative (all-in model)."""
        # Price drops 50% — worst case for a long position
        close = np.array([100.0, 50.0])
        entries = np.array([True, False])
        exits = np.array([False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=50.0,  # 50 bps = aggressive
            commission_rate=0.01,
            commission_minimum=5.0,
            commission_maximum_pct=1.0,
            initial_capital=10_000.0,
        )
        # With 50% price drop + friction, PnL is heavily negative
        assert pnls[0] < 0
        # But equity never goes below zero (can't owe money in long-only)
        assert all(eq >= 0.0 for eq in equity)
        # Final equity should be: qty * exit_fill - exit_commission
        # All components positive, so > 0
        assert equity[-1] > 0

    def test_metrics_from_known_equity_curve(self) -> None:
        """Verify performance metrics against a hand-calculated equity curve.

        Equity: [100, 110, 105, 115, 120] (4 bars of returns)
        Returns: [0.10, -0.04545, 0.09524, 0.04348]
        """
        import math

        from src.backtest.metrics import MetricsCalculator

        equity = np.array([100.0, 110.0, 105.0, 115.0, 120.0])
        returns = np.diff(equity) / equity[:-1]
        # returns = [0.1, -0.04545..., 0.09524..., 0.04348...]

        mean_ret = float(np.mean(returns))
        std_ret = float(np.std(returns, ddof=1))

        # Sharpe (daily, since we pass bar_duration_minutes=390 for daily)
        bars_per_year_daily = 252.0
        expected_sharpe = mean_ret / std_ret * math.sqrt(bars_per_year_daily)

        calc = MetricsCalculator()
        result = calc.compute_all(equity, None, bar_duration_minutes=390.0)

        assert result["sharpe"] == pytest.approx(expected_sharpe, rel=1e-10)

        # Max drawdown: peak at 110, trough at 105 → (105-110)/110 = -0.04545...
        expected_max_dd = (105.0 - 110.0) / 110.0
        assert result["max_drawdown"] == pytest.approx(expected_max_dd, rel=1e-10)

        # Total return: (120-100)/100 = 0.20
        assert result["total_return"] == pytest.approx(0.20, rel=1e-10)

        # CAGR: (120/100)^(252/4) - 1
        expected_cagr = (120.0 / 100.0) ** (bars_per_year_daily / 4.0) - 1.0
        assert result["cagr"] == pytest.approx(expected_cagr, rel=1e-6)

    def test_sharpe_scales_correctly_between_5min_and_daily(self) -> None:
        """Sharpe ratio for same equity curve must differ by sqrt(bars_ratio).

        For 5-min bars: bars/year = (390/5)*252 = 19656
        For daily bars: bars/year = 252
        Ratio: sqrt(19656/252) = sqrt(78) ≈ 8.832

        This confirms the annualization is bar-size-aware — a critical correctness
        property for comparing strategies across different timeframes.
        """
        import math

        from src.backtest.metrics import MetricsCalculator

        rng = np.random.default_rng(12345)
        equity = 100_000.0 + np.cumsum(rng.normal(10.0, 100.0, 500))
        equity = np.maximum(equity, 1.0)

        calc = MetricsCalculator()
        r_5min = calc.compute_all(equity, None, bar_duration_minutes=5.0)
        r_daily = calc.compute_all(equity, None, bar_duration_minutes=390.0)

        sharpe_5min = r_5min["sharpe"]
        sharpe_daily = r_daily["sharpe"]

        assert math.isfinite(sharpe_5min) and math.isfinite(sharpe_daily)
        assert sharpe_daily != 0.0

        expected_ratio = math.sqrt((390.0 / 5.0) * 252.0 / 252.0)  # sqrt(78)
        actual_ratio = sharpe_5min / sharpe_daily
        assert math.isclose(actual_ratio, expected_ratio, rel_tol=1e-10)

    def test_profit_factor_from_known_trades(self) -> None:
        """Profit factor = sum(wins) / abs(sum(losses)), verified by hand."""
        from src.backtest.metrics import profit_factor

        pnls = np.array([100.0, -50.0, 200.0, -30.0, 150.0])
        # Wins: 100 + 200 + 150 = 450
        # Losses: -50 + -30 = -80
        # PF = 450 / 80 = 5.625
        result = profit_factor(np.array([100.0]), pnls)
        assert result == pytest.approx(5.625, rel=1e-10)

    def test_win_rate_from_known_trades(self) -> None:
        """Win rate = winners/total, verified by hand."""
        from src.backtest.metrics import win_rate

        pnls = np.array([100.0, -50.0, 200.0, -30.0, 150.0])
        # 3 winners out of 5 trades = 0.6
        result = win_rate(np.array([100.0]), pnls)
        assert result == pytest.approx(0.6, rel=1e-10)


# ── Short Trade Tests ─────────────────────────────────────────────────────────


class TestShortTrades:
    """Validates short position simulation logic."""

    def test_short_trade_profits_on_price_decline(self) -> None:
        """Short sells at 100, covers at 80 → positive PnL."""
        close = np.array([100.0, 90.0, 80.0])
        entries = np.zeros(3, dtype=np.bool_)
        exits = np.zeros(3, dtype=np.bool_)
        short_entries = np.array([True, False, False])
        short_exits = np.array([False, False, True])
        equity, pnls, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        assert len(pnls) == 1
        assert pnls[0] > 0  # Profit from price decline

    def test_short_trade_loses_on_price_increase(self) -> None:
        """Short sells at 100, covers at 120 → negative PnL."""
        close = np.array([100.0, 110.0, 120.0])
        entries = np.zeros(3, dtype=np.bool_)
        exits = np.zeros(3, dtype=np.bool_)
        short_entries = np.array([True, False, False])
        short_exits = np.array([False, False, True])
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        assert len(pnls) == 1
        assert pnls[0] < 0  # Loss from price increase

    def test_short_pnl_exact_calculation_zero_friction(self) -> None:
        """Verify exact PnL: (entry_fill - exit_fill) * qty."""
        close = np.array([100.0, 80.0])
        entries = np.zeros(2, dtype=np.bool_)
        exits = np.zeros(2, dtype=np.bool_)
        short_entries = np.array([True, False])
        short_exits = np.array([False, True])
        equity, pnls, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        # Short 100 shares at 100 (qty=10000/100=100), cover at 80
        # PnL = (100 - 80) * 100 = 2000
        assert pnls[0] == pytest.approx(2000.0)
        assert records[0]["entry_price"] == pytest.approx(100.0)
        assert records[0]["exit_price"] == pytest.approx(80.0)
        assert records[0]["duration_bars"] == 1

    def test_short_equity_tracks_inverse_price(self) -> None:
        """Mark-to-market: equity increases as price drops (short position)."""
        close = np.array([100.0, 90.0, 80.0, 70.0])
        entries = np.zeros(4, dtype=np.bool_)
        exits = np.zeros(4, dtype=np.bool_)
        short_entries = np.array([True, False, False, False])
        short_exits = np.zeros(4, dtype=np.bool_)  # Never close
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        # Equity should increase as price falls
        assert equity[1] > equity[0]
        assert equity[2] > equity[1]
        assert equity[3] > equity[2]
        assert len(pnls) == 0  # No closed trade

    def test_short_slippage_adverse_direction(self) -> None:
        """Short entry fills LOWER (adverse sell), exit fills HIGHER (adverse buy)."""
        close = np.array([100.0, 80.0])
        entries = np.zeros(2, dtype=np.bool_)
        exits = np.zeros(2, dtype=np.bool_)
        short_entries = np.array([True, False])
        short_exits = np.array([False, True])
        _, pnls_with_slip, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=10.0,  # 10 bps
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        _, pnls_no_slip, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        # Slippage reduces profit on both sides
        assert pnls_with_slip[0] < pnls_no_slip[0]

    def test_short_commission_reduces_pnl(self) -> None:
        """Commission deducted from short trade PnL."""
        close = np.array([100.0, 80.0])
        entries = np.zeros(2, dtype=np.bool_)
        exits = np.zeros(2, dtype=np.bool_)
        short_entries = np.array([True, False])
        short_exits = np.array([False, True])
        _, pnls_with_comm, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.005,
            commission_minimum=1.0,
            commission_maximum_pct=0.5,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        _, pnls_no_comm, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        assert pnls_with_comm[0] < pnls_no_comm[0]

    def test_long_and_short_alternating(self) -> None:
        """Long then short: only one position at a time."""
        close = np.array([100.0, 110.0, 110.0, 90.0])
        entries = np.array([True, False, False, False])  # Long entry bar 0
        exits = np.array([False, True, False, False])  # Long exit bar 1
        short_entries = np.array([False, False, True, False])  # Short entry bar 2
        short_exits = np.array([False, False, False, True])  # Short exit bar 3
        equity, pnls, records = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        assert len(pnls) == 2
        assert pnls[0] > 0  # Long: bought 100, sold 110
        assert pnls[1] > 0  # Short: sold 110, covered 90

    def test_short_ignored_while_long(self) -> None:
        """Short entry signal while in long position is ignored."""
        close = np.array([100.0, 110.0, 105.0])
        entries = np.array([True, False, False])
        exits = np.array([False, False, True])
        short_entries = np.array([False, True, False])  # Fires while long
        short_exits = np.zeros(3, dtype=np.bool_)
        equity, pnls, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            initial_capital=10_000.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        # Only one trade (the long), short signal ignored
        assert len(pnls) == 1

    def test_2d_short_signals(self) -> None:
        """2-D arrays with short signals produce correct shape."""
        n_bars, n_combos = 20, 3
        close = np.tile(np.linspace(100.0, 80.0, n_bars).reshape(-1, 1), (1, n_combos))
        entries = np.zeros((n_bars, n_combos), dtype=np.bool_)
        exits = np.zeros((n_bars, n_combos), dtype=np.bool_)
        short_entries = np.zeros((n_bars, n_combos), dtype=np.bool_)
        short_exits = np.zeros((n_bars, n_combos), dtype=np.bool_)
        short_entries[0, :] = True
        short_exits[-1, :] = True
        equity, _, _ = simulate_portfolio(
            close,
            entries,
            exits,
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=100.0,
            short_entries=short_entries,
            short_exits=short_exits,
        )
        assert equity.shape == (n_bars, n_combos)
        # Price went down → short profits → final equity > initial
        assert equity[-1, 0] > 100_000.0


# ── Vectorbt Short Cross-Validation ──────────────────────────────────────────

vectorbt_installed = False
try:
    import vectorbt  # noqa: F401

    vectorbt_installed = True
except (ImportError, ValueError):
    # ImportError: vectorbt not installed
    # ValueError: plotly version incompatibility (scattermapbox → scattermap rename)
    pass


@pytest.mark.skipif(not vectorbt_installed, reason="vectorbt not installed")
class TestVectorbtShortCrossValidation:
    """Cross-validate short trades between vectorbt and NumPy paths."""

    def test_short_zero_friction_parity(self) -> None:
        """Short-only with zero friction: both engines should match closely."""
        from src.backtest.vectorbt_screener import VectorbtAdapter

        adapter = VectorbtAdapter(
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=0.0,
        )
        n_bars = 50
        close = np.linspace(100.0, 70.0, n_bars)  # Downtrend: shorts profit
        entries = np.zeros((n_bars, 1), dtype=np.bool_)
        exits = np.zeros((n_bars, 1), dtype=np.bool_)
        short_entries = np.zeros((n_bars, 1), dtype=np.bool_)
        short_exits = np.zeros((n_bars, 1), dtype=np.bool_)
        short_entries[5, 0] = True
        short_exits[40, 0] = True

        eq_vbt, pnls_vbt, _ = adapter._run_vectorbt_simulation(
            close, entries, exits, short_entries, short_exits, open_prices=close
        )
        eq_np, pnls_np, _ = adapter._run_numpy_fallback(
            close, entries, exits, short_entries, short_exits, open_prices=close
        )

        # Trade counts should match
        assert len(pnls_vbt[0]) == len(pnls_np[0])
        # Both should be profitable (price declined)
        if len(pnls_vbt[0]) > 0:
            assert pnls_vbt[0][0] > 0
            assert pnls_np[0][0] > 0
        # Equity curves should be close
        np.testing.assert_allclose(eq_vbt, eq_np, rtol=0.01)

    def test_long_and_short_mixed_signals(self) -> None:
        """Long+short with zero friction: trade count and direction match."""
        from src.backtest.vectorbt_screener import VectorbtAdapter

        adapter = VectorbtAdapter(
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=0.0,
        )
        n_bars = 30
        rng = np.random.default_rng(77)
        close = 100.0 + np.cumsum(rng.normal(0.0, 1.0, n_bars))
        close = np.maximum(close, 10.0)

        entries = np.zeros((n_bars, 1), dtype=np.bool_)
        exits = np.zeros((n_bars, 1), dtype=np.bool_)
        short_entries = np.zeros((n_bars, 1), dtype=np.bool_)
        short_exits = np.zeros((n_bars, 1), dtype=np.bool_)
        # Long trade: bars 2→8
        entries[2, 0] = True
        exits[8, 0] = True
        # Short trade: bars 12→20
        short_entries[12, 0] = True
        short_exits[20, 0] = True

        eq_vbt, pnls_vbt, _ = adapter._run_vectorbt_simulation(
            close, entries, exits, short_entries, short_exits, open_prices=close
        )
        eq_np, pnls_np, _ = adapter._run_numpy_fallback(
            close, entries, exits, short_entries, short_exits, open_prices=close
        )

        # Same number of trades
        assert len(pnls_vbt[0]) == len(pnls_np[0])
        # Final equity should be very close (zero friction)
        np.testing.assert_allclose(eq_vbt[-1], eq_np[-1], rtol=0.01)
