"""Property-based tests for MAE/MFE trade analysis (Feature 9.5).

Properties 1-6 validate excursion invariants and value mode consistency.
Properties 7-8 validate adapter round-trip fidelity.
"""

import csv
import math
import shutil
import tempfile
from pathlib import Path

import numpy as np
from hypothesis import given, settings
from hypothesis import strategies as st
from numpy.typing import NDArray

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.backtest.trade_analysis import (
    TradeAnalyzer,
    TradeRecord,
    adapt_from_csv,
    adapt_from_numpy,
)


# ---------------------------------------------------------------------------
# Composite strategies for test data generation
# ---------------------------------------------------------------------------


@st.composite
def _trade_with_prices(
    draw: st.DrawFn,
) -> tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int]:
    """Generate a valid trade with compatible positive high/low arrays where high >= low."""
    n_bars = draw(st.integers(min_value=3, max_value=50))
    entry_bar = draw(st.integers(min_value=0, max_value=n_bars - 2))
    exit_bar = draw(st.integers(min_value=entry_bar + 1, max_value=n_bars - 1))

    entry_price = draw(st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False))
    exit_price = draw(st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False))
    side = draw(st.sampled_from(["LONG", "SHORT"]))
    quantity = draw(st.floats(min_value=0.1, max_value=100.0, allow_nan=False, allow_infinity=False))
    pnl = draw(st.floats(min_value=-5000.0, max_value=5000.0, allow_nan=False, allow_infinity=False))

    # Generate positive low values
    low_values = draw(
        st.lists(
            st.floats(min_value=0.01, max_value=2000.0, allow_nan=False, allow_infinity=False),
            min_size=n_bars,
            max_size=n_bars,
        )
    )
    low = np.array(low_values, dtype=np.float64)

    # Generate high >= low by adding non-negative offsets
    high_offsets = draw(
        st.lists(
            st.floats(min_value=0.0, max_value=200.0, allow_nan=False, allow_infinity=False),
            min_size=n_bars,
            max_size=n_bars,
        )
    )
    high = low + np.array(high_offsets, dtype=np.float64)

    trade = TradeRecord(
        entry_bar=entry_bar,
        exit_bar=exit_bar,
        entry_price=entry_price,
        exit_price=exit_price,
        side=side,
        pnl=pnl,
        quantity=quantity,
    )

    return trade, high, low, n_bars


@st.composite
def _valid_trade_array(draw: st.DrawFn) -> tuple[NDArray[np.void], NDArray[np.float64]]:
    """Generate a valid TRADE_RECORD_DTYPE structured array with compatible close prices."""
    n = draw(st.integers(min_value=1, max_value=8))
    records = np.empty(n, dtype=TRADE_RECORD_DTYPE)

    max_exit = 0
    for i in range(n):
        entry_bar = draw(st.integers(min_value=0, max_value=50))
        exit_bar = draw(st.integers(min_value=entry_bar + 1, max_value=entry_bar + 20))
        entry_price = draw(st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False))
        exit_price = draw(st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False))
        pnl = draw(st.floats(min_value=-1000.0, max_value=1000.0, allow_nan=False, allow_infinity=False))

        records[i]["entry_bar"] = entry_bar
        records[i]["exit_bar"] = exit_bar
        records[i]["entry_price"] = entry_price
        records[i]["exit_price"] = exit_price
        records[i]["pnl"] = pnl
        records[i]["return_pct"] = pnl / entry_price if entry_price != 0 else 0.0
        records[i]["duration_bars"] = exit_bar - entry_bar
        max_exit = max(max_exit, exit_bar)

    close_len = max_exit + draw(st.integers(min_value=1, max_value=5))
    close_values = draw(
        st.lists(
            st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
            min_size=close_len,
            max_size=close_len,
        )
    )
    close = np.array(close_values, dtype=np.float64)

    return records, close


# ---------------------------------------------------------------------------
# Properties 1-6: excursion invariants
# ---------------------------------------------------------------------------


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_1_mae_non_negativity(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """For any trade with non-NaN data, MAE >= 0.  Validates Reqs 3.1, 3.3."""
    trade, high, low, n_bars = data
    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if results[0] is not None:
        assert results[0].mae_price >= 0.0
        assert results[0].mae_dollar >= 0.0
        assert results[0].mae_pct_entry >= 0.0
        assert results[0].mae_pct_position >= 0.0


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_2_mfe_non_negativity(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """For any trade with non-NaN data, MFE >= 0.  Validates Reqs 3.2, 3.4."""
    trade, high, low, n_bars = data
    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if results[0] is not None:
        assert results[0].mfe_price >= 0.0
        assert results[0].mfe_dollar >= 0.0
        assert results[0].mfe_pct_entry >= 0.0
        assert results[0].mfe_pct_position >= 0.0


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_3_mae_upper_bound_long(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """For LONG trades with non-negative lows, MAE (price) <= entry_price.  Validates Req 3.1."""
    trade, high, low, n_bars = data
    if trade.side != "LONG":
        return  # Only applies to LONG

    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if results[0] is not None:
        assert results[0].mae_price <= trade.entry_price + 1e-9


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_4_mfe_consistency_with_pnl(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """For profitable LONG trades (exit > entry), MFE >= exit - entry.  Validates Req 3.2."""
    trade, high, low, n_bars = data
    if trade.side != "LONG" or trade.exit_price <= trade.entry_price:
        return  # Only profitable LONG trades

    # Ensure high array actually covers the exit price
    high_in_range = high[trade.entry_bar : trade.exit_bar + 1]
    if np.nanmax(high_in_range) < trade.exit_price:
        return  # Generated data doesn't support the assertion

    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if results[0] is not None:
        expected_min_mfe = trade.exit_price - trade.entry_price
        assert results[0].mfe_price >= expected_min_mfe - 1e-9


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_5_side_symmetry(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """LONG MAE == SHORT MFE for same data (metamorphic).  Validates Reqs 3.1-3.4."""
    trade, high, low, n_bars = data

    opposite_side = "SHORT" if trade.side == "LONG" else "LONG"
    opposite = TradeRecord(
        entry_bar=trade.entry_bar,
        exit_bar=trade.exit_bar,
        entry_price=trade.entry_price,
        exit_price=trade.exit_price,
        side=opposite_side,
        pnl=trade.pnl,
        quantity=trade.quantity,
    )

    res_a = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    res_b = TradeAnalyzer._compute_excursions([opposite], high, low, n_bars)

    if res_a[0] is not None and res_b[0] is not None:
        assert math.isclose(res_a[0].mae_price, res_b[0].mfe_price, rel_tol=1e-9)
        assert math.isclose(res_a[0].mfe_price, res_b[0].mae_price, rel_tol=1e-9)


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_6_value_mode_round_trip(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """mae_dollar / quantity == mae_price (round-trip).  Validates Reqs 5.1-5.3."""
    trade, high, low, n_bars = data
    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)

    if results[0] is not None:
        rec = results[0]
        if rec.quantity > 0:
            assert math.isclose(rec.mae_dollar / rec.quantity, rec.mae_price, rel_tol=1e-9)
            assert math.isclose(rec.mfe_dollar / rec.quantity, rec.mfe_price, rel_tol=1e-9)


# ---------------------------------------------------------------------------
# Properties 7-8: adapter round-trips
# ---------------------------------------------------------------------------


@given(data=_valid_trade_array())
@settings(max_examples=100)
def test_property_7_numpy_adapter_round_trip(
    data: tuple[NDArray[np.void], NDArray[np.float64]],
) -> None:
    """Adapter preserves entry_bar, exit_bar, entry_price, exit_price, pnl.  Validates Reqs 2.1-2.3."""
    records, close = data
    result = adapt_from_numpy(records, close, side="LONG", quantity=1.0)

    assert len(result) == len(records)
    for i, tr in enumerate(result):
        assert tr.entry_bar == int(records[i]["entry_bar"])
        assert tr.exit_bar == int(records[i]["exit_bar"])
        assert math.isclose(tr.entry_price, float(records[i]["entry_price"]), rel_tol=1e-12)
        assert math.isclose(tr.exit_price, float(records[i]["exit_price"]), rel_tol=1e-12)
        assert math.isclose(tr.pnl, float(records[i]["pnl"]), rel_tol=1e-12)


@given(data=_valid_trade_array())
@settings(max_examples=100)
def test_property_8_csv_adapter_round_trip(
    data: tuple[NDArray[np.void], NDArray[np.float64]],
) -> None:
    """Write TradeRecords to CSV and read back — fields match.  Validates Req 2.4."""
    records, close = data
    original = adapt_from_numpy(records, close, side="LONG", quantity=1.0)

    tmp_dir = Path(tempfile.mkdtemp())
    try:
        csv_path = tmp_dir / "roundtrip.csv"
        cols = ["entry_bar", "exit_bar", "entry_price", "exit_price", "side", "pnl", "quantity"]
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=cols)
            writer.writeheader()
            for tr in original:
                writer.writerow(
                    {
                        "entry_bar": tr.entry_bar,
                        "exit_bar": tr.exit_bar,
                        "entry_price": tr.entry_price,
                        "exit_price": tr.exit_price,
                        "side": tr.side,
                        "pnl": tr.pnl,
                        "quantity": tr.quantity,
                    }
                )

        restored = adapt_from_csv(csv_path)

        assert len(restored) == len(original)
        for orig, rest in zip(original, restored, strict=True):
            assert orig.entry_bar == rest.entry_bar
            assert orig.exit_bar == rest.exit_bar
            assert math.isclose(orig.entry_price, rest.entry_price, rel_tol=1e-12)
            assert math.isclose(orig.exit_price, rest.exit_price, rel_tol=1e-12)
            assert math.isclose(orig.pnl, rest.pnl, rel_tol=1e-12)
            assert orig.side == rest.side
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Properties 9-13: integration properties (Task 15.2)
# ---------------------------------------------------------------------------


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_9_aggregate_stats_consistency(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """Mean equals sum/count and median equals np.median.  Validates Req 9.1."""
    trade, high, low, n_bars = data
    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if results[0] is None:
        return
    mae_arr = np.array([results[0].mae_price], dtype=np.float64)
    stats = TradeAnalyzer._compute_aggregate_stats(mae_arr)
    if stats.mean is not None:
        assert math.isclose(stats.mean, float(np.mean(mae_arr)), rel_tol=1e-9)
    if stats.median is not None:
        assert math.isclose(stats.median, float(np.median(mae_arr)), rel_tol=1e-9)


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_11_holding_period_inclusivity(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """Bars outside [entry_bar, exit_bar] do not affect MAE/MFE.  Validates Req 3.5."""
    trade, high, low, n_bars = data

    # Compute baseline excursion
    baseline = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if baseline[0] is None:
        return

    # Modify bars OUTSIDE the holding period with extreme values
    high_mod = high.copy()
    low_mod = low.copy()
    if trade.entry_bar > 0:
        high_mod[0] = 999999.0
        low_mod[0] = 0.001
    if trade.exit_bar + 1 < n_bars:
        high_mod[trade.exit_bar + 1] = 999999.0
        low_mod[trade.exit_bar + 1] = 0.001

    modified = TradeAnalyzer._compute_excursions([trade], high_mod, low_mod, n_bars)
    assert modified[0] is not None
    assert math.isclose(baseline[0].mae_price, modified[0].mae_price, rel_tol=1e-9)
    assert math.isclose(baseline[0].mfe_price, modified[0].mfe_price, rel_tol=1e-9)


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_12_percentile_monotonicity(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """Percentiles are monotonically non-decreasing.  Validates Req 9.1."""
    trade, high, low, n_bars = data
    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if results[0] is None:
        return
    # Build a small array for stats (single value works but percentiles are all equal)
    arr = np.array([results[0].mae_price, results[0].mfe_price], dtype=np.float64)
    stats = TradeAnalyzer._compute_aggregate_stats(arr)
    if stats.pct_10 is not None and stats.pct_90 is not None:
        assert stats.pct_10 <= stats.pct_25 + 1e-12  # type: ignore[operator]
        assert stats.pct_25 <= stats.pct_75 + 1e-12  # type: ignore[operator]
        assert stats.pct_75 <= stats.pct_90 + 1e-12  # type: ignore[operator]


@given(data=_trade_with_prices())
@settings(max_examples=100)
def test_property_13_position_size_default_computation(
    data: tuple[TradeRecord, NDArray[np.float64], NDArray[np.float64], int],
) -> None:
    """When position_size is None, pct_position = dollar / (entry * qty) * 100.  Validates Reqs 1.4, 5.3."""
    trade, high, low, n_bars = data
    # trade already has position_size=None by default
    results = TradeAnalyzer._compute_excursions([trade], high, low, n_bars)
    if results[0] is None:
        return
    rec = results[0]
    expected_pos_size = trade.entry_price * trade.quantity
    if expected_pos_size > 0 and rec.mae_dollar > 0:
        expected_pct = (rec.mae_dollar / expected_pos_size) * 100.0
        assert math.isclose(rec.mae_pct_position, expected_pct, rel_tol=1e-9)


# ---------------------------------------------------------------------------
# Property 10: Entry Factor Completeness (Task 15.2 gap)
# ---------------------------------------------------------------------------


@given(
    n_bars=st.integers(min_value=30, max_value=60),
    period=st.integers(min_value=5, max_value=15),
)
@settings(max_examples=100)
def test_property_10_entry_factor_completeness(n_bars: int, period: int) -> None:
    """For trades past warmup, entry factor is finite; within warmup, it is None.

    Validates Reqs 8.3, 8.4.
    """
    import pandas as pd

    from src.backtest.trade_analysis import EntryFactorConfig, TradeAnalyzer, TradeRecord

    rng = np.random.default_rng(42)
    close = 100.0 + np.cumsum(rng.standard_normal(n_bars) * 0.5)
    close = np.maximum(close, 1.0)
    idx = pd.date_range("2024-01-02", periods=n_bars, freq="5min", tz="UTC")
    df = pd.DataFrame(
        {
            "open": close,
            "high": close + 1.0,
            "low": np.maximum(close - 1.0, 0.01),
            "close": close,
            "volume": np.ones(n_bars) * 1000.0,
        },
        index=idx,
    )

    config = EntryFactorConfig(indicator_name="sma", params={"period": period})

    # Trade within warmup (entry_bar < period - 1)
    warmup_bar = max(0, period - 3)  # guaranteed within warmup
    if warmup_bar + 1 < n_bars:
        trade_warmup = TradeRecord(
            entry_bar=warmup_bar,
            exit_bar=min(warmup_bar + 2, n_bars - 1) if warmup_bar + 2 < n_bars else warmup_bar + 1,
            entry_price=float(close[warmup_bar]),
            exit_price=float(close[min(warmup_bar + 2, n_bars - 1)]),
            side="LONG",
            pnl=1.0,
            quantity=1.0,
        )
        factors_w = TradeAnalyzer._compute_entry_factors([trade_warmup], df, config)
        # SMA(period) produces NaN for bars < period-1
        assert factors_w[0] is None, f"Expected None for warmup bar {warmup_bar} with period={period}"

    # Trade past warmup (entry_bar >= period)
    past_bar = min(period + 5, n_bars - 2)
    if past_bar + 1 < n_bars:
        trade_past = TradeRecord(
            entry_bar=past_bar,
            exit_bar=past_bar + 1,
            entry_price=float(close[past_bar]),
            exit_price=float(close[past_bar + 1]),
            side="LONG",
            pnl=1.0,
            quantity=1.0,
        )
        factors_p = TradeAnalyzer._compute_entry_factors([trade_past], df, config)
        assert factors_p[0] is not None, f"Expected finite for bar {past_bar} with period={period}"
        assert math.isfinite(factors_p[0])
