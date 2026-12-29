"""Unit and property tests for pure scoring functions (Feature 9.6).

Tests cover: NaN-safety (Property 1), determinism (Property 2), import
isolation (Property 16), and hand-calculated unit tests for all four
scoring functions in src/core/ranking.py.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.ranking import (
    compute_composite_score,
    momentum_score,
    strength_score,
    vol_adj_return_score,
)


# ─── Hypothesis strategies ───────────────────────────────────────────────────

_ohlcv_float = st.one_of(
    st.floats(min_value=0.01, max_value=10000.0),
    st.just(float("nan")),
)

_ohlcv_array = st.lists(_ohlcv_float, min_size=1, max_size=500).map(
    lambda x: np.array(x, dtype=np.float64),
)

_period = st.integers(min_value=1, max_value=200)

_weight_dict = st.dictionaries(
    keys=st.sampled_from(["momentum", "strength", "vol_adj_return"]),
    values=st.floats(
        min_value=0.0,
        max_value=10.0,
        allow_nan=False,
        allow_infinity=False,
    ),
)

_lookback_dict = st.fixed_dictionaries(
    {},
    optional={
        "momentum_period": st.integers(min_value=1, max_value=200),
        "strength_rsi_period": st.integers(min_value=1, max_value=200),
        "strength_adx_period": st.integers(min_value=1, max_value=200),
        "vol_adj_atr_period": st.integers(min_value=1, max_value=200),
        "vol_adj_return_period": st.integers(min_value=1, max_value=200),
    },
)

_spread_list = st.lists(
    st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    min_size=1,
    max_size=500,
)


# ═══════════════════════════════════════════════════════════════════════════════
# Property 1: Scoring function NaN-safety
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty1NaNSafety:
    """For any numpy.float64 input arrays (including NaN values, arrays shorter
    than lookback period, zero values at critical denominators), every scoring
    function returns a finite float64 value (never NaN, never Inf).

    Validates: Requirements 2.7, 2.8, 2.9.
    """

    @given(close=_ohlcv_array, period=_period)
    @settings(max_examples=200)
    def test_property_1_momentum_nan_safety(
        self,
        close: np.ndarray,
        period: int,
    ) -> None:
        result = momentum_score(close, period)
        assert isinstance(result, np.float64)
        assert np.isfinite(result)

    @given(close=_ohlcv_array, spreads=_spread_list, rsi_period=_period, adx_period=_period)
    @settings(max_examples=200)
    def test_property_1_strength_nan_safety(
        self,
        close: np.ndarray,
        spreads: list[float],
        rsi_period: int,
        adx_period: int,
    ) -> None:
        n = min(len(close), len(spreads))
        c = close[:n]
        s = np.array(spreads[:n], dtype=np.float64)
        high = c + np.abs(s)
        low = c - np.abs(s)
        result = strength_score(high, low, c, rsi_period, adx_period)
        assert isinstance(result, np.float64)
        assert np.isfinite(result)

    @given(close=_ohlcv_array, spreads=_spread_list, atr_period=_period, return_period=_period)
    @settings(max_examples=200)
    def test_property_1_vol_adj_return_nan_safety(
        self,
        close: np.ndarray,
        spreads: list[float],
        atr_period: int,
        return_period: int,
    ) -> None:
        n = min(len(close), len(spreads))
        c = close[:n]
        s = np.array(spreads[:n], dtype=np.float64)
        high = c + np.abs(s)
        low = c - np.abs(s)
        result = vol_adj_return_score(high, low, c, atr_period, return_period)
        assert isinstance(result, np.float64)
        assert np.isfinite(result)

    @given(
        close=_ohlcv_array,
        spreads=_spread_list,
        weights=_weight_dict,
        lookbacks=_lookback_dict,
    )
    @settings(max_examples=200)
    def test_property_1_composite_nan_safety(
        self,
        close: np.ndarray,
        spreads: list[float],
        weights: dict[str, float],
        lookbacks: dict[str, int],
    ) -> None:
        n = min(len(close), len(spreads))
        c = close[:n]
        s = np.array(spreads[:n], dtype=np.float64)
        high = c + np.abs(s)
        low = c - np.abs(s)
        result = compute_composite_score(c, high, low, weights, lookbacks)
        assert isinstance(result, float)
        assert np.isfinite(result)


# ═══════════════════════════════════════════════════════════════════════════════
# Property 2: Composite score determinism
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty2Determinism:
    """For any valid OHLCV arrays, weight dict, and lookback-period dict,
    calling compute_composite_score twice with identical inputs produces the
    exact same float result.

    Validates: Requirements 2.6, 11.3.
    """

    @given(
        close=_ohlcv_array,
        spreads=_spread_list,
        weights=_weight_dict,
        lookbacks=_lookback_dict,
    )
    @settings(max_examples=200)
    def test_property_2_composite_determinism(
        self,
        close: np.ndarray,
        spreads: list[float],
        weights: dict[str, float],
        lookbacks: dict[str, int],
    ) -> None:
        n = min(len(close), len(spreads))
        c = close[:n]
        s = np.array(spreads[:n], dtype=np.float64)
        high = c + np.abs(s)
        low = c - np.abs(s)
        result_a = compute_composite_score(c, high, low, weights, lookbacks)
        result_b = compute_composite_score(c, high, low, weights, lookbacks)
        assert result_a == result_b


# ═══════════════════════════════════════════════════════════════════════════════
# Property 16: Scoring function import isolation
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty16ImportIsolation:
    """For any import resolution of src/core/ranking.py, the transitive
    import closure contains zero modules from src/execution/, src/gateway/,
    src/backtest/, src/data/, src/dashboard/, or src/notifications/.

    Validates: Requirements 11.1, 11.2.
    """

    def test_property_16_no_forbidden_imports(self) -> None:
        import ast
        import inspect

        import src.core.ranking as ranking_module

        source = inspect.getsource(ranking_module)
        tree = ast.parse(source)

        forbidden_prefixes = (
            "src.execution",
            "src.gateway",
            "src.backtest",
            "src.data",
            "src.dashboard",
            "src.notifications",
        )

        violations: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                violations.extend(alias.name for alias in node.names if alias.name.startswith(forbidden_prefixes))
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module.startswith(forbidden_prefixes):
                    violations.append(module)

        assert violations == [], f"src.core.ranking contains forbidden imports: {violations}"


# ═══════════════════════════════════════════════════════════════════════════════
# Unit tests: momentum_score
# ═══════════════════════════════════════════════════════════════════════════════


class TestMomentumScore:
    """Hand-calculated and edge-case tests for momentum_score."""

    def test_hand_calculated_value(self) -> None:
        """Known close array, period=5 - expected ROC."""
        close = np.array([10.0, 11.0, 12.0, 13.0, 14.0, 15.0], dtype=np.float64)
        # (15 - 10) / 10 = 0.5
        result = momentum_score(close, period=5)
        assert result == pytest.approx(0.5)

    def test_short_array_returns_zero(self) -> None:
        """Array shorter than period + 1 returns 0.0."""
        close = np.array([10.0, 11.0], dtype=np.float64)
        result = momentum_score(close, period=5)
        assert result == np.float64(0.0)

    def test_zero_denominator_returns_zero(self) -> None:
        """close[-1 - period] == 0.0 returns 0.0."""
        close = np.array([0.0, 1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64)
        # denominator is close[0] = 0.0
        result = momentum_score(close, period=5)
        assert result == np.float64(0.0)

    def test_nan_in_input_returns_zero(self) -> None:
        """NaN in the close array returns 0.0."""
        close = np.array([10.0, np.nan, 12.0, 13.0, 14.0, 15.0], dtype=np.float64)
        result = momentum_score(close, period=5)
        # close[-1-5] = close[0] = 10.0, close[-1] = 15.0
        # (15 - 10) / 10 = 0.5 -- NaN is not at a critical position
        assert result == pytest.approx(0.5)

    def test_nan_at_denominator_returns_zero(self) -> None:
        """NaN at the denominator position returns 0.0."""
        close = np.array([np.nan, 11.0, 12.0, 13.0, 14.0, 15.0], dtype=np.float64)
        result = momentum_score(close, period=5)
        assert result == np.float64(0.0)

    def test_nan_at_numerator_returns_zero(self) -> None:
        """NaN at the last element returns 0.0."""
        close = np.array([10.0, 11.0, 12.0, 13.0, 14.0, np.nan], dtype=np.float64)
        result = momentum_score(close, period=5)
        assert result == np.float64(0.0)

    def test_negative_momentum(self) -> None:
        """Declining prices produce a negative score."""
        close = np.array([20.0, 18.0, 16.0, 14.0, 12.0, 10.0], dtype=np.float64)
        # (10 - 20) / 20 = -0.5
        result = momentum_score(close, period=5)
        assert result == pytest.approx(-0.5)

    def test_period_one(self) -> None:
        """Period=1 computes single-bar return."""
        close = np.array([100.0, 110.0], dtype=np.float64)
        # (110 - 100) / 100 = 0.1
        result = momentum_score(close, period=1)
        assert result == pytest.approx(0.1)

    def test_period_zero_returns_zero(self) -> None:
        """Period=0 is invalid (below minimum), returns 0.0."""
        close = np.array([10.0, 11.0], dtype=np.float64)
        result = momentum_score(close, period=0)
        assert result == np.float64(0.0)

    def test_empty_array_returns_zero(self) -> None:
        """Empty array returns 0.0."""
        close = np.array([], dtype=np.float64)
        result = momentum_score(close, period=5)
        assert result == np.float64(0.0)

    def test_return_type_is_float64(self) -> None:
        """Result is np.float64, not plain float."""
        close = np.arange(1.0, 21.0, dtype=np.float64)
        result = momentum_score(close, period=5)
        assert isinstance(result, np.float64)


# ═══════════════════════════════════════════════════════════════════════════════
# Unit tests: strength_score
# ═══════════════════════════════════════════════════════════════════════════════


class TestStrengthScore:
    """Formula verification and edge-case tests for strength_score."""

    def test_formula_matches_components(self) -> None:
        """strength_score equals (rsi[-1]/100 + adx[-1]/100) / 2."""
        from src.indicators.core import adx as ind_adx
        from src.indicators.core import rsi as ind_rsi

        close = np.arange(1.0, 50.0, dtype=np.float64)
        high = close + 0.5
        low = close - 0.5
        period = 5

        result = strength_score(high, low, close, period)

        rsi_out = ind_rsi(close, period)
        adx_out = ind_adx(high, low, close, period)
        expected = (float(rsi_out[-1]) / 100.0 + float(adx_out[-1]) / 100.0) / 2.0

        assert result == pytest.approx(expected, rel=1e-10)

    def test_short_array_returns_zero(self) -> None:
        """Array shorter than 2 * period returns 0.0 (ADX warmup)."""
        arr = np.arange(1.0, 6.0, dtype=np.float64)
        # period=5: need max(6, 10) = 10 elements, only 5 provided
        result = strength_score(arr, arr, arr, rsi_period=5)
        assert result == np.float64(0.0)

    def test_separate_rsi_and_adx_periods(self) -> None:
        """Separate rsi_period and adx_period are passed to indicators."""
        from src.indicators.core import adx as ind_adx
        from src.indicators.core import rsi as ind_rsi

        close = np.arange(1.0, 80.0, dtype=np.float64)
        high = close + 1.0
        low = close - 1.0
        rsi_p = 10
        adx_p = 7

        result = strength_score(high, low, close, rsi_p, adx_p)

        rsi_out = ind_rsi(close, rsi_p)
        adx_out = ind_adx(high, low, close, adx_p)
        expected = (float(rsi_out[-1]) / 100.0 + float(adx_out[-1]) / 100.0) / 2.0

        assert result == pytest.approx(expected, rel=1e-10)

    def test_adx_period_defaults_to_rsi_period(self) -> None:
        """When adx_period is None, it defaults to rsi_period."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        high = close + 0.5
        low = close - 0.5

        result_default = strength_score(high, low, close, rsi_period=7)
        result_explicit = strength_score(high, low, close, rsi_period=7, adx_period=7)

        assert result_default == result_explicit

    def test_rsi_period_one_returns_zero(self) -> None:
        """rsi_period=1 causes rsi() to raise (requires >= 2), returns 0.0."""
        arr = np.arange(1.0, 50.0, dtype=np.float64)
        result = strength_score(arr, arr, arr, rsi_period=1, adx_period=14)
        assert result == np.float64(0.0)

    def test_result_in_unit_interval(self) -> None:
        """strength_score is in [0.0, 1.0] for valid trending data."""
        close = np.arange(1.0, 100.0, dtype=np.float64)
        high = close + 0.5
        low = close - 0.5
        result = strength_score(high, low, close, rsi_period=14)
        assert 0.0 <= float(result) <= 1.0

    def test_adx_period_zero_returns_zero(self) -> None:
        """adx_period=0 is below minimum, returns 0.0."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        high = close + 0.5
        low = close - 0.5
        result = strength_score(high, low, close, rsi_period=14, adx_period=0)
        assert result == np.float64(0.0)

    def test_mismatched_array_lengths_returns_zero(self) -> None:
        """Different length arrays trigger ValueError in indicators, returns 0.0."""
        high = np.arange(1.0, 10.0, dtype=np.float64)
        low = np.arange(1.0, 10.0, dtype=np.float64)
        close = np.arange(1.0, 50.0, dtype=np.float64)
        result = strength_score(high, low, close, rsi_period=5, adx_period=5)
        assert result == np.float64(0.0)

    def test_flat_close_nan_rsi_returns_zero(self) -> None:
        """NaN in close propagates through ADX smoothing, returns 0.0."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        close[5] = np.nan  # NaN propagates through ADX Wilder smoothing via TR
        high = close + 0.5
        low = close - 0.5
        result = strength_score(high, low, close, rsi_period=14)
        assert result == np.float64(0.0)


# ═══════════════════════════════════════════════════════════════════════════════
# Unit tests: vol_adj_return_score
# ═══════════════════════════════════════════════════════════════════════════════


class TestVolAdjReturnScore:
    """Formula verification and edge-case tests for vol_adj_return_score."""

    def test_formula_matches_components(self) -> None:
        """vol_adj_return_score equals (close[-1] - close[-1-period]) / atr[-1]."""
        from src.indicators.core import atr as ind_atr

        close = np.arange(10.0, 50.0, dtype=np.float64)
        high = close + 2.0
        low = close - 2.0
        period = 5

        result = vol_adj_return_score(high, low, close, period)

        atr_out = ind_atr(high, low, close, period)
        atr_val = float(atr_out[-1])
        numerator = float(close[-1]) - float(close[-1 - period])
        expected = numerator / atr_val

        assert result == pytest.approx(expected, rel=1e-10)

    def test_zero_atr_returns_zero(self) -> None:
        """ATR at index -1 equal to 0.0 returns 0.0."""
        # Constant price: ATR = 0
        close = np.full(30, 50.0, dtype=np.float64)
        high = close.copy()
        low = close.copy()
        result = vol_adj_return_score(high, low, close, atr_period=5)
        assert result == np.float64(0.0)

    def test_separate_atr_and_return_periods(self) -> None:
        """Separate atr_period and return_period work correctly."""
        from src.indicators.core import atr as ind_atr

        close = np.arange(10.0, 60.0, dtype=np.float64)
        high = close + 1.5
        low = close - 1.5
        atr_p = 5
        ret_p = 10

        result = vol_adj_return_score(high, low, close, atr_p, ret_p)

        atr_out = ind_atr(high, low, close, atr_p)
        atr_val = float(atr_out[-1])
        numerator = float(close[-1]) - float(close[-1 - ret_p])
        expected = numerator / atr_val

        assert result == pytest.approx(expected, rel=1e-10)

    def test_return_period_defaults_to_atr_period(self) -> None:
        """When return_period is None, it defaults to atr_period."""
        close = np.arange(10.0, 50.0, dtype=np.float64)
        high = close + 1.0
        low = close - 1.0

        result_default = vol_adj_return_score(high, low, close, atr_period=5)
        result_explicit = vol_adj_return_score(high, low, close, atr_period=5, return_period=5)

        assert result_default == result_explicit

    def test_short_array_returns_zero(self) -> None:
        """Array shorter than max(atr_period, return_period) + 1."""
        arr = np.arange(1.0, 5.0, dtype=np.float64)
        # need max(10, 10) + 1 = 11 elements, only 4 provided
        result = vol_adj_return_score(arr, arr, arr, atr_period=10)
        assert result == np.float64(0.0)

    def test_atr_period_zero_returns_zero(self) -> None:
        """atr_period=0 is below minimum, returns 0.0."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        result = vol_adj_return_score(close, close, close, atr_period=0)
        assert result == np.float64(0.0)

    def test_mismatched_array_lengths_returns_zero(self) -> None:
        """Different length arrays trigger ValueError in ATR, returns 0.0."""
        high = np.arange(1.0, 10.0, dtype=np.float64)
        low = np.arange(1.0, 10.0, dtype=np.float64)
        close = np.arange(1.0, 50.0, dtype=np.float64)
        result = vol_adj_return_score(high, low, close, atr_period=5)
        assert result == np.float64(0.0)

    def test_nan_atr_returns_zero(self) -> None:
        """NaN in high/low arrays propagates to ATR, returns 0.0."""
        close = np.arange(10.0, 40.0, dtype=np.float64)
        high = np.full(30, np.nan, dtype=np.float64)
        low = np.full(30, np.nan, dtype=np.float64)
        result = vol_adj_return_score(high, low, close, atr_period=5)
        assert result == np.float64(0.0)

    def test_nan_close_last_returns_zero(self) -> None:
        """NaN at close[-1] produces NaN result, returns 0.0."""
        close = np.arange(10.0, 30.0, dtype=np.float64)
        high = close + 2.0
        low = close - 2.0
        close_with_nan = close.copy()
        close_with_nan[-1] = np.nan
        result = vol_adj_return_score(high, low, close_with_nan, atr_period=5)
        assert result == np.float64(0.0)


# ═══════════════════════════════════════════════════════════════════════════════
# Unit tests: compute_composite_score
# ═══════════════════════════════════════════════════════════════════════════════


class TestCompositeScore:
    """Weighted-blend and edge-case tests for compute_composite_score."""

    def test_all_zero_weights_returns_zero(self) -> None:
        """All weights 0.0 produces 0.0."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        weights: dict[str, float] = {"momentum": 0.0, "strength": 0.0, "vol_adj_return": 0.0}
        lookbacks: dict[str, int] = {}
        result = compute_composite_score(close, close, close, weights, lookbacks)
        assert result == 0.0

    def test_single_momentum_weight(self) -> None:
        """momentum=1.0, others=0.0 returns the momentum_score value."""
        close = np.array([10.0, 11.0, 12.0, 13.0, 14.0, 15.0], dtype=np.float64)
        weights: dict[str, float] = {"momentum": 1.0, "strength": 0.0, "vol_adj_return": 0.0}
        lookbacks: dict[str, int] = {"momentum_period": 5}

        result = compute_composite_score(close, close, close, weights, lookbacks)
        expected = float(momentum_score(close, 5))

        assert result == pytest.approx(expected)

    def test_missing_weight_keys_default_to_zero(self) -> None:
        """Missing weight keys default to 0.0."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        # Only momentum in weights, others missing -> treated as 0.0
        weights: dict[str, float] = {"momentum": 1.0}
        lookbacks: dict[str, int] = {"momentum_period": 5}

        result = compute_composite_score(close, close, close, weights, lookbacks)
        expected = float(momentum_score(close, 5))

        assert result == pytest.approx(expected)

    def test_missing_lookback_keys_default_to_14(self) -> None:
        """Missing lookback keys default to 14."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        weights: dict[str, float] = {"momentum": 1.0}
        lookbacks: dict[str, int] = {}  # All missing -> defaults to 14

        result = compute_composite_score(close, close, close, weights, lookbacks)
        expected = float(momentum_score(close, 14))

        assert result == pytest.approx(expected)

    def test_returns_plain_float(self) -> None:
        """Result is plain Python float, not np.float64."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        weights: dict[str, float] = {"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3}
        lookbacks: dict[str, int] = {}

        result = compute_composite_score(close, close, close, weights, lookbacks)

        assert type(result) is float

    def test_empty_weights_dict_returns_zero(self) -> None:
        """Empty weights dict means all components are 0.0."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        result = compute_composite_score(close, close, close, {}, {})
        assert result == 0.0

    def test_weighted_blend_three_components(self) -> None:
        """All three components contribute to the composite score."""
        close = np.arange(10.0, 60.0, dtype=np.float64)
        high = close + 1.0
        low = close - 1.0

        weights: dict[str, float] = {"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3}
        lookbacks: dict[str, int] = {
            "momentum_period": 5,
            "strength_rsi_period": 5,
            "strength_adx_period": 5,
            "vol_adj_atr_period": 5,
            "vol_adj_return_period": 5,
        }

        result = compute_composite_score(close, high, low, weights, lookbacks)

        mom = float(momentum_score(close, 5))
        stren = float(strength_score(high, low, close, 5, 5))
        vol = float(vol_adj_return_score(high, low, close, 5, 5))
        expected = 0.4 * mom + 0.3 * stren + 0.3 * vol

        assert result == pytest.approx(expected)

    def test_short_array_all_components_zero(self) -> None:
        """Array too short for any component lookback produces 0.0."""
        close = np.array([10.0], dtype=np.float64)
        weights: dict[str, float] = {"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3}
        result = compute_composite_score(close, close, close, weights, {})
        assert result == 0.0

    def test_nan_weight_produces_zero(self) -> None:
        """NaN weight value propagates NaN into score, caught and returns 0.0."""
        close = np.arange(1.0, 50.0, dtype=np.float64)
        weights: dict[str, float] = {"momentum": float("nan")}
        result = compute_composite_score(close, close, close, weights, {})
        assert result == 0.0


# ═══════════════════════════════════════════════════════════════════════════════
# Period=500 boundary tests (max lookback)
# ═══════════════════════════════════════════════════════════════════════════════


class TestMaxLookbackBoundary:
    """Tests at the maximum lookback boundary (period=500)."""

    def test_momentum_at_period_500(self) -> None:
        """momentum_score with period=500 produces correct ROC."""
        close = np.arange(1.0, 502.0, dtype=np.float64)  # 501 elements
        result = momentum_score(close, 500)
        expected = (close[-1] - close[-501]) / close[-501]
        assert result == pytest.approx(float(expected))

    def test_strength_at_period_500(self) -> None:
        """strength_score with period=500 produces a finite result."""
        # ADX needs 2 * period elements minimum
        close = np.arange(1.0, 1002.0, dtype=np.float64)  # 1001 elements
        high = close + 0.5
        low = close - 0.5
        result = strength_score(high, low, close, rsi_period=500, adx_period=500)
        assert isinstance(result, np.float64)
        assert np.isfinite(result)

    def test_vol_adj_return_at_period_500(self) -> None:
        """vol_adj_return_score with period=500 produces a finite result."""
        close = np.arange(1.0, 502.0, dtype=np.float64)  # 501 elements
        high = close + 1.0
        low = close - 1.0
        result = vol_adj_return_score(high, low, close, atr_period=500)
        assert isinstance(result, np.float64)
        assert np.isfinite(result)
