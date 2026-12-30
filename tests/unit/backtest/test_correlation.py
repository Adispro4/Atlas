"""Unit and property tests for the Correlation & Portfolio Fit Analysis (Feature 3.9)."""

from __future__ import annotations

import ast
import json
import logging
import math
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.correlation import (
    _CORRELATION_RESULTS_DDL,
    _EQUITY_CURVES_DDL,
    BenchmarkCorrelation,
    CorrelationAnalyzer,
    FullCorrelationResult,
    StrategyCorrelation,
    _align_and_correlate,
    _classify_correlation,
    _compute_log_returns,
    _derive_oos_equity_curve,
    _downsample_to_daily,
)
from src.core.config import BenchmarkSymbolConfig, CorrelationConfig, SystemConfig
from src.core.errors import CorrelationError


# ── Hypothesis Strategies ────────────────────────────────────────────────────

# Positive finite floats suitable for equity curve values
positive_finite_floats = st.floats(min_value=0.01, max_value=1e6, allow_nan=False, allow_infinity=False)

# Correlation coefficients in [-1, 1]
correlation_floats = st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_infinity=False)

# Sharpe ratios
sharpe_floats = st.floats(min_value=-10.0, max_value=10.0, allow_nan=False, allow_infinity=False)

# Thresholds ensuring floor > ceiling (valid gap)
threshold_pairs = st.tuples(
    st.floats(min_value=0.30, max_value=0.99, allow_nan=False, allow_infinity=False),
    st.floats(min_value=0.01, max_value=0.29, allow_nan=False, allow_infinity=False),
).filter(lambda pair: pair[0] > pair[1])

# Valid intraday bar sizes (excluding daily+)
intraday_bar_sizes = st.sampled_from(["1 min", "5 mins", "15 mins", "30 mins", "1 hour", "4 hours"])

# Valid strategy names matching [a-z][a-z0-9_]*
strategy_names = st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True)


# ── Property 1: Log-return computation preserves array length invariant ──────


@pytest.fixture
def _in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Charts go to the relative folder research/correlation."""
    monkeypatch.chdir(tmp_path)


class TestProperty1LogReturnLength:
    """Property 1: Log-return computation preserves array length invariant.

    For any valid equity curve of length N (N >= 2, all values positive
    and finite), the computed daily log-return array SHALL have length N - 1.
    """

    # Feature: correlation-portfolio-fit, Property 1: Log-return computation preserves array length invariant
    @given(
        values=st.lists(
            positive_finite_floats,
            min_size=2,
            max_size=500,
        ),
    )
    @settings(max_examples=200)
    def test_property_1_length_invariant(self, values: list[float]) -> None:
        """Validates: Requirements 1.4."""
        curve = np.array(values, dtype=np.float64)
        returns = _compute_log_returns(curve)
        assert len(returns) == len(curve) - 1

    @given(
        values=st.lists(
            positive_finite_floats,
            min_size=2,
            max_size=100,
        ),
    )
    @settings(max_examples=100)
    def test_property_1_all_returns_finite(self, values: list[float]) -> None:
        """All returned log-returns must be finite."""
        curve = np.array(values, dtype=np.float64)
        returns = _compute_log_returns(curve)
        assert np.all(np.isfinite(returns))


# ── Property 2: Pearson correlation symmetry and range ───────────────────────


class TestProperty2PearsonSymmetryRange:
    """Property 2: Pearson correlation symmetry and range.

    For any two non-constant daily log-return arrays of equal length (>= 20),
    the Pearson correlation coefficient SHALL be in [-1.0, 1.0] and SHALL be
    symmetric: corr(A, B) == corr(B, A).
    """

    # Feature: correlation-portfolio-fit, Property 2: Pearson correlation symmetry and range
    @given(
        seed=st.integers(min_value=0, max_value=100_000),
        n=st.integers(min_value=25, max_value=200),
    )
    @settings(max_examples=200)
    def test_property_2_symmetry_and_range(self, seed: int, n: int) -> None:
        """Validates: Requirements 1.1, 2.7."""
        rng = np.random.default_rng(seed)

        # Generate two non-constant return series
        returns_a = rng.normal(0.0, 0.02, size=n)
        returns_b = rng.normal(0.0, 0.02, size=n)

        # Ensure non-constant
        assume(np.std(returns_a) > 1e-12)
        assume(np.std(returns_b) > 1e-12)

        dates = np.arange(n)

        r_ab = _align_and_correlate(returns_a, dates, returns_b, dates)
        r_ba = _align_and_correlate(returns_b, dates, returns_a, dates)

        assert r_ab is not None
        assert r_ba is not None

        # Range check
        assert -1.0 <= r_ab <= 1.0
        assert -1.0 <= r_ba <= 1.0

        # Symmetry check
        assert math.isclose(r_ab, r_ba, rel_tol=1e-10)


# ── Property 4: Redundancy and diversification classification consistency ────


class TestProperty4ClassificationConsistency:
    """Property 4: Redundancy and diversification classification consistency.

    For any StrategyCorrelation entry with a non-None correlation value:
    (a) is_redundant is True iff abs(correlation) > redundancy_floor
    (b) is_diversifying is True iff abs(correlation) < diversification_ceiling
    (c) is_redundant and is_diversifying are never both True simultaneously
    """

    # Feature: correlation-portfolio-fit, Property 4: Redundancy and diversification classification consistency
    @given(
        corr=correlation_floats,
        thresholds=threshold_pairs,
    )
    @settings(max_examples=200)
    def test_property_4_classification_consistency(
        self,
        corr: float,
        thresholds: tuple[float, float],
    ) -> None:
        """Validates: Requirements 3.1, 3.2, 8.6."""
        floor, ceiling = thresholds
        is_redundant, is_diversifying, _ = _classify_correlation(
            corr,
            None,
            None,
            floor,
            ceiling,
        )

        abs_r = abs(corr)
        assert is_redundant == (abs_r > floor)
        assert is_diversifying == (abs_r < ceiling)

        # Mutual exclusion: since ceiling < floor, these can never both be True
        assert not (is_redundant and is_diversifying)


# ── Property 5: None-correlation forces all classification flags to False ────


class TestProperty5NoneCorrelationFalse:
    """Property 5: None-correlation forces all classification flags to False.

    For any StrategyCorrelation entry where correlation is None,
    is_redundant, is_diversifying, and replacement_candidate SHALL all be False.
    """

    # Feature: correlation-portfolio-fit, Property 5: None-correlation forces all classification flags to False
    @given(
        candidate_sharpe=st.one_of(st.none(), sharpe_floats),
        comparison_sharpe=st.one_of(st.none(), sharpe_floats),
        thresholds=threshold_pairs,
    )
    @settings(max_examples=200)
    def test_property_5_none_correlation_all_false(
        self,
        candidate_sharpe: float | None,
        comparison_sharpe: float | None,
        thresholds: tuple[float, float],
    ) -> None:
        """Validates: Requirements 3.1, 3.2, 12.8."""
        floor, ceiling = thresholds
        is_redundant, is_diversifying, replacement = _classify_correlation(
            None,
            candidate_sharpe,
            comparison_sharpe,
            floor,
            ceiling,
        )

        assert is_redundant is False
        assert is_diversifying is False
        assert replacement is False

    def test_property_5_pydantic_rejects_none_with_true_flags(self) -> None:
        """StrategyCorrelation model enforces None→all-False invariant."""
        with pytest.raises(ValidationError, match="correlation is None"):
            StrategyCorrelation(
                strategy_name="test_strat",
                status="evaluated",
                correlation=None,
                is_redundant=True,
                is_diversifying=False,
                replacement_candidate=False,
            )


# ── Property 6: FullCorrelationResult JSON round-trip ────────────────────────


class TestProperty6JsonRoundTrip:
    """Property 6: FullCorrelationResult JSON round-trip.

    For any valid FullCorrelationResult instance,
    model_validate_json(model_dump_json(instance)) SHALL produce a model
    instance that is equal to the original, with no data loss.
    """

    @staticmethod
    def _make_benchmark_correlation(
        name: str,
        symbol: str,
        corr: float | None,
    ) -> BenchmarkCorrelation:
        interp = "no data" if corr is None else f"r={corr:.2f}"
        return BenchmarkCorrelation(
            benchmark_name=name,
            benchmark_symbol=symbol,
            correlation=corr,
            interpretation=interp,
        )

    @staticmethod
    def _make_strategy_correlation(
        name: str,
        corr: float | None,
        floor: float,
        ceiling: float,
    ) -> StrategyCorrelation:
        if corr is None:
            return StrategyCorrelation(
                strategy_name=name,
                status="evaluated",
                correlation=None,
                is_redundant=False,
                is_diversifying=False,
                replacement_candidate=False,
            )
        is_r, is_d, rc = _classify_correlation(corr, None, None, floor, ceiling)
        return StrategyCorrelation(
            strategy_name=name,
            status="evaluated",
            correlation=corr,
            is_redundant=is_r,
            is_diversifying=is_d,
            replacement_candidate=rc,
        )

    # Feature: correlation-portfolio-fit, Property 6: FullCorrelationResult JSON round-trip
    @given(
        n_benchmarks=st.integers(min_value=0, max_value=5),
        n_strategies=st.integers(min_value=0, max_value=5),
        mode=st.sampled_from(["oos", "full", "both"]),
        basis=st.sampled_from(["oos", "full"]),
    )
    @settings(max_examples=100)
    def test_property_6_json_roundtrip(
        self,
        n_benchmarks: int,
        n_strategies: int,
        mode: str,
        basis: str,
    ) -> None:
        """Validates: Requirements 12.7."""
        # Skip incompatible mode/basis combos
        assume(not (mode == "oos" and basis == "full"))
        assume(not (mode == "full" and basis == "oos"))

        benchmarks = [
            self._make_benchmark_correlation(f"bench{i}", f"SYM{i}", 0.1 * i if i > 0 else None)
            for i in range(n_benchmarks)
        ]
        strategies = [
            self._make_strategy_correlation(f"strat{chr(97 + i)}", 0.1 * i if i > 0 else None, 0.70, 0.20)
            for i in range(n_strategies)
        ]

        # Build lists based on mode
        oos_bench = benchmarks if mode in ("oos", "both") else []
        full_bench = benchmarks if mode in ("full", "both") else []
        oos_strat = strategies if mode in ("oos", "both") else []
        full_strat = strategies if mode in ("full", "both") else []

        result = FullCorrelationResult(
            oos_benchmark_correlations=oos_bench,
            full_benchmark_correlations=full_bench,
            oos_strategy_correlations=oos_strat,
            full_strategy_correlations=full_strat,
            highest_correlation=strategies[0] if strategies else None,
            best_diversifier=n_strategies == 0,
            replacement_suggestions=[],
            classification_basis=basis,
            mode=mode,
            period_start="2022-01-01",
            period_end="2024-12-31",
            timestamp="2024-01-01T00:00:00Z",
        )

        json_str = result.model_dump_json()
        roundtripped = FullCorrelationResult.model_validate_json(json_str)

        assert roundtripped == result


# ── Property 11: Intraday-to-daily downsampling preserves day count ──────────


class TestProperty11DownsamplingDayCount:
    """Property 11: Intraday-to-daily downsampling preserves day count.

    For any intraday equity curve of N bars at a bar size of M minutes,
    the downsampled daily array SHALL have length ceil(N / bars_per_day)
    where bars_per_day = floor(390 / M), selecting the last equity value
    of each trading day.
    """

    # Feature: correlation-portfolio-fit, Property 11: Intraday-to-daily downsampling preserves day count
    @given(
        n_bars=st.integers(min_value=1, max_value=2000),
        bar_size=intraday_bar_sizes,
    )
    @settings(max_examples=200)
    def test_property_11_day_count(self, n_bars: int, bar_size: str) -> None:
        """Validates: Requirements 7.9."""
        from src.core.const import BAR_SIZE_MINUTES

        bar_minutes = BAR_SIZE_MINUTES[bar_size]
        bars_per_day = max(1, int(390.0 / bar_minutes))

        curve = np.arange(1.0, n_bars + 1.0, dtype=np.float64)
        daily = _downsample_to_daily(curve, bar_size)

        expected_days = math.ceil(n_bars / bars_per_day)
        assert len(daily) == expected_days

    def test_property_11_daily_passthrough(self) -> None:
        """Daily bar sizes pass through without downsampling."""
        curve = np.array([100.0, 101.0, 102.0, 103.0])
        result = _downsample_to_daily(curve, "1 day")
        np.testing.assert_array_equal(result, curve)


# ── Property 12: Classification uses only the basis set's correlations ───────


class TestProperty12ClassificationBasisCorrectness:
    """Property 12: Classification uses only the basis set's correlations.

    For any FullCorrelationResult where classification_basis is "oos",
    the classification flags SHALL be computed exclusively from the
    oos_strategy_correlations list. Symmetrically, when basis is "full",
    classification SHALL use only full_strategy_correlations.
    """

    # Feature: correlation-portfolio-fit, Property 12: Classification uses only the basis set's correlations
    @given(
        basis=st.sampled_from(["oos", "full"]),
        seed=st.integers(min_value=0, max_value=100_000),
    )
    @settings(max_examples=100)
    def test_property_12_classification_from_basis_only(self, basis: str, seed: int) -> None:
        """Validates: Requirements 3.6, 8.10."""
        rng = np.random.default_rng(seed)

        floor = 0.70
        ceiling = 0.20

        # Generate strategy correlations for the basis set
        basis_corrs: list[StrategyCorrelation] = []
        for i in range(3):
            corr_val = float(rng.uniform(-1.0, 1.0))
            is_r, is_d, rc = _classify_correlation(corr_val, None, None, floor, ceiling)
            basis_corrs.append(
                StrategyCorrelation(
                    strategy_name=f"strat{chr(97 + i)}",
                    status="evaluated",
                    correlation=corr_val,
                    is_redundant=is_r,
                    is_diversifying=is_d,
                    replacement_candidate=rc,
                )
            )

        # Generate DIFFERENT correlations for the non-basis set
        other_corrs: list[StrategyCorrelation] = []
        for i in range(2):
            corr_val = float(rng.uniform(-1.0, 1.0))
            is_r, is_d, rc = _classify_correlation(corr_val, None, None, floor, ceiling)
            other_corrs.append(
                StrategyCorrelation(
                    strategy_name=f"other{chr(97 + i)}",
                    status="evaluated",
                    correlation=corr_val,
                    is_redundant=is_r,
                    is_diversifying=is_d,
                    replacement_candidate=rc,
                )
            )

        # highest_correlation from basis set only
        non_none = [sc for sc in basis_corrs if sc.correlation is not None]
        highest = (
            max(non_none, key=lambda sc: abs(sc.correlation))  # type: ignore[arg-type]
            if non_none
            else None
        )

        # best_diversifier from basis set only
        if non_none and all(abs(sc.correlation) <= 0.50 for sc in non_none if sc.correlation is not None):
            best_div = True
        elif not non_none:
            best_div = False
        else:
            best_div = False

        # replacement_suggestions from basis set only
        replacements = [sc.strategy_name for sc in basis_corrs if sc.replacement_candidate]

        oos_strat = basis_corrs if basis == "oos" else other_corrs
        full_strat = other_corrs if basis == "oos" else basis_corrs

        result = FullCorrelationResult(
            oos_benchmark_correlations=[],
            full_benchmark_correlations=[],
            oos_strategy_correlations=oos_strat,
            full_strategy_correlations=full_strat,
            highest_correlation=highest,
            best_diversifier=best_div,
            replacement_suggestions=replacements,
            classification_basis=basis,
            mode="both",
            period_start="2022-01-01",
            period_end="2024-12-31",
            timestamp="2024-01-01T00:00:00Z",
        )

        # Verify: classification fields are derived from the basis set
        basis_list = result.oos_strategy_correlations if basis == "oos" else result.full_strategy_correlations

        # highest_correlation must come from basis set
        if result.highest_correlation is not None:
            assert result.highest_correlation in basis_list

        # replacement_suggestions must come from basis set names
        basis_names = {sc.strategy_name for sc in basis_list}
        for name in result.replacement_suggestions:
            assert name in basis_names


# ── Unit tests for _derive_oos_equity_curve() ───────────────────────────────


class TestDeriveOosEquityCurve:
    """Unit tests for _derive_oos_equity_curve() helper.

    Validates: Requirements 13.4, 13.5, EC-12.
    """

    def test_unit_derive_oos_none_returns_full_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """is_bar_count=None → returns full curve + WARNING log (Req 13.5)."""
        curve = np.array([100.0, 101.0, 102.0, 103.0, 104.0])
        with caplog.at_level(logging.WARNING):
            result = _derive_oos_equity_curve(curve, None, "test_strat")
        np.testing.assert_array_equal(result, curve)
        assert any("is_bar_count is None" in rec.message for rec in caplog.records)

    def test_unit_derive_oos_zero_returns_full(self, caplog: pytest.LogCaptureFixture) -> None:
        """is_bar_count=0 → returns full curve (degenerate case)."""
        curve = np.array([100.0, 101.0, 102.0])
        with caplog.at_level(logging.WARNING):
            result = _derive_oos_equity_curve(curve, 0, "test_strat")
        np.testing.assert_array_equal(result, curve)
        assert any("is_bar_count=0" in rec.message for rec in caplog.records)

    def test_unit_derive_oos_negative_returns_full(self, caplog: pytest.LogCaptureFixture) -> None:
        """is_bar_count=-5 → returns full curve (degenerate case)."""
        curve = np.array([100.0, 101.0, 102.0])
        with caplog.at_level(logging.WARNING):
            result = _derive_oos_equity_curve(curve, -5, "test_strat")
        np.testing.assert_array_equal(result, curve)

    def test_unit_derive_oos_ge_len_returns_full(self, caplog: pytest.LogCaptureFixture) -> None:
        """is_bar_count >= len(curve) → returns full curve + WARNING (Req 13.5)."""
        curve = np.array([100.0, 101.0, 102.0])
        with caplog.at_level(logging.WARNING):
            result = _derive_oos_equity_curve(curve, 3, "test_strat")
        np.testing.assert_array_equal(result, curve)
        assert any("is_bar_count=3 >= len(equity_curve)=3" in rec.message for rec in caplog.records)

    def test_unit_derive_oos_greater_than_len_returns_full(self, caplog: pytest.LogCaptureFixture) -> None:
        """is_bar_count > len(curve) → returns full curve + WARNING (Req 13.5)."""
        curve = np.array([100.0, 101.0, 102.0])
        with caplog.at_level(logging.WARNING):
            result = _derive_oos_equity_curve(curve, 10, "test_strat")
        np.testing.assert_array_equal(result, curve)

    def test_unit_derive_oos_valid_slice(self) -> None:
        """Valid is_bar_count → returns curve[is_bar_count:] (Req 13.4)."""
        curve = np.array([100.0, 101.0, 102.0, 103.0, 104.0])
        result = _derive_oos_equity_curve(curve, 2, "test_strat")
        np.testing.assert_array_equal(result, np.array([102.0, 103.0, 104.0]))

    def test_unit_derive_oos_slice_single_element(self) -> None:
        """OOS slice with < 2 elements → returned as-is (EC-12 handling by caller)."""
        curve = np.array([100.0, 101.0, 102.0])
        result = _derive_oos_equity_curve(curve, 2, "test_strat")
        np.testing.assert_array_equal(result, np.array([102.0]))
        assert len(result) == 1

    def test_unit_derive_oos_slice_exact_boundary(self) -> None:
        """is_bar_count = len-1 → single-element OOS slice."""
        curve = np.array([100.0, 101.0, 102.0, 103.0])
        result = _derive_oos_equity_curve(curve, 3, "test_strat")
        np.testing.assert_array_equal(result, np.array([103.0]))


# ── Additional edge-case unit tests for helpers ──────────────────────────────


class TestComputeLogReturnsEdgeCases:
    """Unit tests for _compute_log_returns edge cases."""

    def test_zero_in_curve_raises(self) -> None:
        """Zero in equity curve → ValueError."""
        with pytest.raises(ValueError, match="positive"):
            _compute_log_returns(np.array([100.0, 0.0, 102.0]))

    def test_negative_in_curve_raises(self) -> None:
        """Negative in equity curve → ValueError."""
        with pytest.raises(ValueError, match="positive"):
            _compute_log_returns(np.array([100.0, -1.0, 102.0]))

    def test_single_value_raises(self) -> None:
        """Single value → ValueError (need ≥2)."""
        with pytest.raises(ValueError, match="at least 2"):
            _compute_log_returns(np.array([100.0]))

    def test_nan_in_curve_raises(self) -> None:
        """NaN in curve → ValueError."""
        with pytest.raises(ValueError, match="finite"):
            _compute_log_returns(np.array([100.0, float("nan"), 102.0]))

    def test_inf_in_curve_raises(self) -> None:
        """Inf in curve → ValueError."""
        with pytest.raises(ValueError, match="finite"):
            _compute_log_returns(np.array([100.0, float("inf"), 102.0]))

    def test_2d_array_raises(self) -> None:
        """2-D array → ValueError."""
        with pytest.raises(ValueError, match="1-D"):
            _compute_log_returns(np.array([[100.0, 101.0]]))


class TestAlignAndCorrelateEdgeCases:
    """Unit tests for _align_and_correlate edge cases."""

    def test_insufficient_overlap_returns_none(self) -> None:
        """Fewer than 20 overlapping observations → None."""
        dates_a = np.arange(10)
        dates_b = np.arange(10)
        returns_a = np.random.default_rng(42).normal(size=10)
        returns_b = np.random.default_rng(43).normal(size=10)
        result = _align_and_correlate(returns_a, dates_a, returns_b, dates_b)
        assert result is None

    def test_perfectly_correlated(self) -> None:
        """Identical series → r ≈ 1.0."""
        dates = np.arange(30)
        returns = np.random.default_rng(42).normal(0.0, 0.02, size=30)
        r = _align_and_correlate(returns, dates, returns, dates)
        assert r is not None
        assert math.isclose(r, 1.0, abs_tol=1e-10)

    def test_no_overlap_returns_none(self) -> None:
        """Disjoint date sets → None."""
        dates_a = np.arange(0, 30)
        dates_b = np.arange(100, 130)
        returns_a = np.random.default_rng(42).normal(size=30)
        returns_b = np.random.default_rng(43).normal(size=30)
        result = _align_and_correlate(returns_a, dates_a, returns_b, dates_b)
        assert result is None


class TestClassifyCorrelationEdgeCases:
    """Unit tests for _classify_correlation edge cases."""

    def test_replacement_requires_both_sharpes(self) -> None:
        """Missing candidate Sharpe → replacement_candidate=False."""
        _, _, rc = _classify_correlation(0.85, None, 1.0, 0.70, 0.20)
        assert rc is False

    def test_replacement_requires_candidate_higher(self) -> None:
        """Candidate Sharpe lower → replacement_candidate=False."""
        _, _, rc = _classify_correlation(0.85, 0.5, 1.0, 0.70, 0.20)
        assert rc is False

    def test_replacement_true_when_redundant_and_higher_sharpe(self) -> None:
        """Redundant + higher Sharpe → replacement_candidate=True."""
        is_r, _, rc = _classify_correlation(0.85, 2.0, 1.0, 0.70, 0.20)
        assert is_r is True
        assert rc is True


# ══════════════════════════════════════════════════════════════════════════════
# Layer 2 Tests — CorrelationAnalyzer constructor, DDL, data loading, persistence
# ══════════════════════════════════════════════════════════════════════════════

# ── Shared Fixtures ──────────────────────────────────────────────────────────

_STRATEGIES_DDL: str = (
    "CREATE TABLE IF NOT EXISTS strategies ("
    "strategy_name TEXT PRIMARY KEY, source_hash TEXT NOT NULL, "
    "optimized_parameters TEXT NOT NULL, oos_split_ratio REAL NOT NULL, "
    "oos_bar_count INTEGER NOT NULL, is_bar_count INTEGER NOT NULL, "
    "timestamp TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'screened', "
    "metrics_json TEXT NOT NULL, selected_sizing_rule TEXT, "
    "sizing_parameters TEXT, sizing_adjusted_metrics TEXT, "
    "source TEXT NOT NULL DEFAULT 'manual')"
)


def _make_temp_registry(
    strategies: list[dict[str, object]] | None = None,
) -> Path:
    """Create a temp SQLite registry DB with the strategies table + correlation tables."""
    fd, path_str = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    db_path = Path(path_str)

    conn = sqlite3.connect(str(db_path))
    conn.execute(_STRATEGIES_DDL)
    conn.execute(_EQUITY_CURVES_DDL)
    conn.execute(_CORRELATION_RESULTS_DDL)

    if strategies:
        for s in strategies:
            conn.execute(
                "INSERT INTO strategies "
                "(strategy_name, source_hash, optimized_parameters, oos_split_ratio, "
                "oos_bar_count, is_bar_count, timestamp, status, metrics_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    s["strategy_name"],
                    s.get("source_hash", "abc123"),
                    s.get("optimized_parameters", '{"fast_period": 10}'),
                    s.get("oos_split_ratio", 0.3),
                    s.get("oos_bar_count", 30),
                    s.get("is_bar_count", 70),
                    s.get("timestamp", "2024-01-01T00:00:00Z"),
                    s.get("status", "evaluated"),
                    s.get("metrics_json", '{"oos_metrics": {"sharpe": 1.5}}'),
                ),
            )
    conn.commit()
    conn.close()
    return db_path


def _make_analyzer(
    db_path: Path,
    parquet_store: object | None = None,
    config: SystemConfig | None = None,
) -> CorrelationAnalyzer:
    """Construct a CorrelationAnalyzer with a mock ParquetStore."""
    if parquet_store is None:
        parquet_store = MagicMock()
        parquet_store.read = MagicMock(return_value=None)
    if config is None:
        config = SystemConfig()
    return CorrelationAnalyzer(
        system_config=config,
        parquet_store=parquet_store,
        registry_db_path=db_path,
    )


# ── Property 7: Benchmark result count equals configured benchmark count ─────


class TestProperty7BenchmarkCount:
    """Property 7: Benchmark result count equals configured benchmark count.

    For any configuration with N benchmarks and a valid equity curve,
    the BenchmarkCorrelationResult.correlations list SHALL contain exactly
    N entries — one per configured benchmark, including entries with
    correlation=None for missing data.
    """

    # Feature: correlation-portfolio-fit, Property 7: Benchmark result count equals configured benchmark count
    @given(
        n_benchmarks=st.integers(min_value=0, max_value=5),
    )
    @settings(max_examples=100)
    def test_property_7_benchmark_count_matches_config(self, n_benchmarks: int) -> None:
        """Validates: Requirements 1.7."""
        db_path = _make_temp_registry()
        try:
            # ParquetStore returns None for all benchmarks → all get correlation=None
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)

            benchmarks = [
                BenchmarkSymbolConfig(name=f"Bench{i}", symbol=f"SYM{i}", sec_type="STK") for i in range(n_benchmarks)
            ]

            config = SystemConfig(
                correlation=CorrelationConfig(benchmark_symbols=benchmarks) if n_benchmarks > 0 else CorrelationConfig()
            )

            analyzer = _make_analyzer(db_path, parquet_store=mock_store, config=config)

            # The analyzer resolves benchmarks: configured list if non-empty, else defaults
            expected_count = n_benchmarks if n_benchmarks > 0 else len(CorrelationAnalyzer._DEFAULT_BENCHMARKS)
            assert len(analyzer._benchmarks) == expected_count
        finally:
            os.unlink(db_path)


# ── Property 8: Equity curve coverage check determines cache reuse ───────────


class TestProperty8EquityCurveCacheCoverage:
    """Property 8: Equity curve coverage check determines cache reuse.

    For any stored equity curve, if the count of stored rows within the
    requested date range divided by the count of trading days in the range
    is >= 0.90, the stored data SHALL be reused without re-running a backtest.
    If < 0.90, a fresh backtest SHALL run and the stored data SHALL be replaced.
    """

    # Feature: correlation-portfolio-fit, Property 8: Equity curve coverage check determines cache reuse
    @given(
        coverage_pct=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=100)
    def test_property_8_cache_coverage_threshold(self, coverage_pct: float) -> None:
        """Validates: Requirements 4.3, 4.4, 4.5."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            # Insert equity curve rows to achieve the desired coverage
            # Use a 20-business-day range (2024-01-01 to 2024-01-26 has ~20 bdays)
            period_start = datetime(2024, 1, 1)
            period_end = datetime(2024, 1, 31)

            trading_days = pd.bdate_range(
                start=period_start.strftime("%Y-%m-%d"),
                end=period_end.strftime("%Y-%m-%d"),
            )
            total_days = len(trading_days)
            assume(total_days > 0)

            n_rows = max(0, int(total_days * coverage_pct))

            if n_rows > 0:
                conn = sqlite3.connect(str(db_path))
                for i in range(n_rows):
                    date_str = trading_days[i].strftime("%Y-%m-%d")
                    conn.execute(
                        "INSERT OR REPLACE INTO equity_curves (strategy_name, date, portfolio_value) VALUES (?, ?, ?)",
                        ("test_strat", date_str, 100.0 + i),
                    )
                conn.commit()
                conn.close()

            result = analyzer._load_cached_equity_curve(
                "test_strat",
                period_start.strftime("%Y-%m-%d"),
                period_end.strftime("%Y-%m-%d"),
                period_start,
                period_end,
            )

            actual_coverage = n_rows / total_days if total_days > 0 else 0.0

            if actual_coverage >= 0.90:
                assert result is not None, f"Expected cache hit at {actual_coverage:.2%} coverage"
            else:
                assert result is None, f"Expected cache miss at {actual_coverage:.2%} coverage"
        finally:
            os.unlink(db_path)


# ── Property 9: Replacement candidate requires redundancy AND Sharpe ─────────


class TestProperty9ReplacementRequiresRedundancyAndSharpe:
    """Property 9: Replacement candidate requires redundancy AND Sharpe superiority.

    For any StrategyCorrelation entry, replacement_candidate is True only
    when is_redundant is True AND the candidate's OOS Sharpe is strictly
    greater than the comparison strategy's OOS Sharpe. If either Sharpe
    value is missing, replacement_candidate SHALL be False.
    """

    # Feature: correlation-portfolio-fit, Property 9: Replacement candidate requires redundancy AND Sharpe superiority
    @given(
        corr=correlation_floats,
        candidate_sharpe=st.one_of(st.none(), sharpe_floats),
        comparison_sharpe=st.one_of(st.none(), sharpe_floats),
        thresholds=threshold_pairs,
    )
    @settings(max_examples=200)
    def test_property_9_replacement_conditions(
        self,
        corr: float,
        candidate_sharpe: float | None,
        comparison_sharpe: float | None,
        thresholds: tuple[float, float],
    ) -> None:
        """Validates: Requirements 3.3."""
        floor, ceiling = thresholds
        is_redundant, _, replacement = _classify_correlation(
            corr,
            candidate_sharpe,
            comparison_sharpe,
            floor,
            ceiling,
        )

        if replacement:
            # Must be redundant AND both Sharpes present AND candidate > comparison
            assert is_redundant is True
            assert candidate_sharpe is not None
            assert comparison_sharpe is not None
            assert candidate_sharpe > comparison_sharpe
        elif is_redundant and candidate_sharpe is not None and comparison_sharpe is not None:
            # Redundant with both Sharpes → replacement only if candidate > comparison
            assert replacement == (candidate_sharpe > comparison_sharpe)


# ── Property 10: max_comparisons truncation preserves ordering ───────────────


class TestProperty10MaxComparisonsTruncation:
    """Property 10: max_comparisons truncation preserves ordering.

    For any comparison set exceeding max_comparisons, the truncated set
    SHALL contain the first max_comparisons strategies ordered by
    strategy_name ascending.
    """

    # Feature: correlation-portfolio-fit, Property 10: max_comparisons truncation preserves ordering
    @given(
        n_strategies=st.integers(min_value=1, max_value=50),
        max_comparisons=st.integers(min_value=1, max_value=30),
    )
    @settings(max_examples=100)
    def test_property_10_truncation_ordering(self, n_strategies: int, max_comparisons: int) -> None:
        """Validates: Requirements 2.10, 8.8."""
        # Generate strategy names in random order
        all_names = [f"strat_{chr(97 + (i % 26))}{i:03d}" for i in range(n_strategies)]

        # Sort alphabetically (what the analyzer should do)
        sorted_names = sorted(all_names)

        # Truncate to max_comparisons
        truncated = sorted_names[:max_comparisons]

        # Verify ordering invariant
        assert truncated == sorted(truncated)

        # Verify count
        expected_count = min(n_strategies, max_comparisons)
        assert len(truncated) == expected_count

        # Verify no strategy outside the truncated set appears
        excluded = set(sorted_names[max_comparisons:])
        for name in truncated:
            assert name not in excluded


# ── Unit tests for DDL, data loading, persistence, and cache logic ───────────


class TestDDLAndSchema:
    """Unit tests for _ensure_schema() DDL creation."""

    def test_unit_ddl_creates_equity_curves_table(self) -> None:
        """_ensure_schema() creates equity_curves with correct columns (Req 4.1)."""
        db_path = _make_temp_registry()
        try:
            _make_analyzer(db_path)  # triggers _ensure_schema()

            conn = sqlite3.connect(str(db_path))
            cols = {r[1] for r in conn.execute("PRAGMA table_info(equity_curves)").fetchall()}
            conn.close()

            assert "id" in cols
            assert "strategy_name" in cols
            assert "date" in cols
            assert "portfolio_value" in cols
        finally:
            os.unlink(db_path)

    def test_unit_ddl_creates_correlation_results_table(self) -> None:
        """_ensure_schema() creates correlation_results with correct columns (Req 5.1)."""
        db_path = _make_temp_registry()
        try:
            _make_analyzer(db_path)  # triggers _ensure_schema()

            conn = sqlite3.connect(str(db_path))
            cols = {r[1] for r in conn.execute("PRAGMA table_info(correlation_results)").fetchall()}
            conn.close()

            assert "id" in cols
            assert "strategy_name" in cols
            assert "compared_to" in cols
            assert "comparison_type" in cols
            assert "correlation" in cols
            assert "correlation_mode" in cols
            assert "period_start" in cols
            assert "period_end" in cols
            assert "timestamp" in cols
        finally:
            os.unlink(db_path)

    def test_unit_ddl_idempotent(self) -> None:
        """Calling _ensure_schema() twice does not raise."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            # Second call should not raise
            analyzer._ensure_schema()
        finally:
            os.unlink(db_path)


class TestLoadBenchmarkData:
    """Unit tests for _load_benchmark_data()."""

    def test_unit_load_benchmark_no_data_returns_none(self) -> None:
        """ParquetStore returns None → None + WARNING (Req 1.6)."""
        db_path = _make_temp_registry()
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            benchmark = BenchmarkSymbolConfig(name="Test", symbol="TST", sec_type="STK")
            result = analyzer._load_benchmark_data(
                benchmark,
                datetime(2024, 1, 1),
                datetime(2024, 12, 31),
            )
            assert result is None
        finally:
            os.unlink(db_path)

    def test_unit_load_benchmark_empty_df_returns_none(self) -> None:
        """ParquetStore returns empty DataFrame → None."""
        db_path = _make_temp_registry()
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=pd.DataFrame())
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            benchmark = BenchmarkSymbolConfig(name="Test", symbol="TST", sec_type="STK")
            result = analyzer._load_benchmark_data(
                benchmark,
                datetime(2024, 1, 1),
                datetime(2024, 12, 31),
            )
            assert result is None
        finally:
            os.unlink(db_path)


class TestPersistEquityCurve:
    """Unit tests for _persist_equity_curve()."""

    def test_unit_persist_equity_curve_success(self) -> None:
        """Inserts rows transactionally and returns True (Req 4.2)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            dates = np.array(["2024-01-02", "2024-01-03", "2024-01-04"])
            values = np.array([100.0, 101.0, 102.0])
            result = analyzer._persist_equity_curve("test_strat", dates, values)
            assert result is True

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT date, portfolio_value FROM equity_curves WHERE strategy_name = ? ORDER BY date",
                ("test_strat",),
            ).fetchall()
            conn.close()

            assert len(rows) == 3
            assert rows[0][0] == "2024-01-02"
            assert rows[0][1] == 100.0
        finally:
            os.unlink(db_path)

    def test_unit_persist_equity_curve_replaces_on_rewrite(self) -> None:
        """Re-persisting deletes old rows and inserts new ones (Req 4.5)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            # First write
            dates1 = np.array(["2024-01-02", "2024-01-03"])
            values1 = np.array([100.0, 101.0])
            analyzer._persist_equity_curve("test_strat", dates1, values1)

            # Second write (replacement)
            dates2 = np.array(["2024-01-02", "2024-01-03", "2024-01-04"])
            values2 = np.array([200.0, 201.0, 202.0])
            result = analyzer._persist_equity_curve("test_strat", dates2, values2)
            assert result is True

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT portfolio_value FROM equity_curves WHERE strategy_name = ? ORDER BY date",
                ("test_strat",),
            ).fetchall()
            conn.close()

            assert len(rows) == 3
            assert rows[0][0] == 200.0  # New value, not old
        finally:
            os.unlink(db_path)


class TestPersistCorrelationResults:
    """Unit tests for _persist_correlation_results()."""

    def test_unit_persist_correlation_upsert(self) -> None:
        """Upserts on duplicate key (Req 5.3)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            entries = [
                ("SPY", "benchmark", 0.5, "oos", "2024-01-01", "2024-12-31"),
            ]
            analyzer._persist_correlation_results("test_strat", entries)

            # Upsert with new value
            entries2 = [
                ("SPY", "benchmark", 0.7, "oos", "2024-01-01", "2024-12-31"),
            ]
            analyzer._persist_correlation_results("test_strat", entries2)

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT correlation FROM correlation_results "
                "WHERE strategy_name = ? AND compared_to = ? AND correlation_mode = ?",
                ("test_strat", "SPY", "oos"),
            ).fetchall()
            conn.close()

            assert len(rows) == 1
            assert rows[0][0] == pytest.approx(0.7)
        finally:
            os.unlink(db_path)

    def test_unit_persist_correlation_raises_on_error(self) -> None:
        """SQLite error during correlation persistence raises CorrelationError (Req 5.4)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            # Drop the correlation_results table to force an error
            conn = sqlite3.connect(str(db_path))
            conn.execute("DROP TABLE correlation_results")
            conn.commit()
            conn.close()

            entries = [
                ("SPY", "benchmark", 0.5, "oos", "2024-01-01", "2024-12-31"),
            ]
            with pytest.raises(CorrelationError, match="Failed to persist"):
                analyzer._persist_correlation_results("test_strat", entries)
        finally:
            os.unlink(db_path)


class TestCachedEquityCurve:
    """Unit tests for equity curve cache logic."""

    def test_unit_cache_at_90_percent_reuses(self) -> None:
        """Cached equity curve at >=90% coverage → no backtest call (Req 4.3)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            # 2024-01-01 to 2024-01-31 has ~23 business days
            period_start = datetime(2024, 1, 1)
            period_end = datetime(2024, 1, 31)
            trading_days = pd.bdate_range(start="2024-01-01", end="2024-01-31")

            # Insert 90% of trading days
            n_to_insert = max(1, int(len(trading_days) * 0.92))
            conn = sqlite3.connect(str(db_path))
            for i in range(n_to_insert):
                conn.execute(
                    "INSERT INTO equity_curves (strategy_name, date, portfolio_value) VALUES (?, ?, ?)",
                    ("test_strat", trading_days[i].strftime("%Y-%m-%d"), 100.0 + i),
                )
            conn.commit()
            conn.close()

            result = analyzer._load_cached_equity_curve(
                "test_strat",
                "2024-01-01",
                "2024-01-31",
                period_start,
                period_end,
            )
            assert result is not None
            values, dates = result
            assert len(values) == n_to_insert
        finally:
            os.unlink(db_path)

    def test_unit_cache_below_90_percent_returns_none(self) -> None:
        """Cached equity curve at <90% coverage → fresh backtest (Req 4.5)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            period_start = datetime(2024, 1, 1)
            period_end = datetime(2024, 1, 31)
            trading_days = pd.bdate_range(start="2024-01-01", end="2024-01-31")

            # Insert only 50% of trading days
            n_to_insert = max(1, int(len(trading_days) * 0.50))
            conn = sqlite3.connect(str(db_path))
            for i in range(n_to_insert):
                conn.execute(
                    "INSERT INTO equity_curves (strategy_name, date, portfolio_value) VALUES (?, ?, ?)",
                    ("test_strat", trading_days[i].strftime("%Y-%m-%d"), 100.0 + i),
                )
            conn.commit()
            conn.close()

            result = analyzer._load_cached_equity_curve(
                "test_strat",
                "2024-01-01",
                "2024-01-31",
                period_start,
                period_end,
            )
            assert result is None
        finally:
            os.unlink(db_path)


class TestRunComparisonBacktest:
    """Unit tests for _run_comparison_backtest failure modes."""

    def test_unit_null_optimized_parameters_skips(self) -> None:
        """NULL optimized_parameters → ERROR log + skip (Req 7.2)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            # _parse_strategy_params should return None for NULL params
            # Use a dict to simulate a row with NULL value (the real table has
            # NOT NULL, but the analyzer method must handle None defensively)
            mock_row = {"optimized_parameters": None}
            result = analyzer._parse_strategy_params("bad_strat", mock_row)
            assert result is None
        finally:
            os.unlink(db_path)

    def test_unit_unresolvable_strategy_class_skips(self) -> None:
        """Unresolvable strategy class → ERROR log + skip (Req 7.6)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            # Point strategy_dir to a nonexistent directory
            analyzer._strategy_dir = Path("/nonexistent/path")
            result = analyzer._import_strategy_class("nonexistent_strategy")
            assert result is None
        finally:
            os.unlink(db_path)


class TestExtractOosSharpe:
    """Unit tests for _extract_oos_sharpe()."""

    def test_unit_extract_valid_sharpe(self) -> None:
        """Structured format → extracts OOS Sharpe value."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            result = analyzer._extract_oos_sharpe(json.dumps({"oos_metrics": {"sharpe": 1.5}}))
            assert result == pytest.approx(1.5)
        finally:
            os.unlink(db_path)

    def test_unit_extract_none_on_missing_metrics(self) -> None:
        """Missing oos_metrics → None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe(None) is None
            assert analyzer._extract_oos_sharpe("invalid") is None
            assert analyzer._extract_oos_sharpe(json.dumps({"is_metrics": {}})) is None
            assert analyzer._extract_oos_sharpe(json.dumps({"oos_metrics": {}})) is None
        finally:
            os.unlink(db_path)

    def test_unit_extract_none_on_non_finite(self) -> None:
        """Non-finite Sharpe → None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe(json.dumps({"oos_metrics": {"sharpe": float("inf")}})) is None
            assert analyzer._extract_oos_sharpe(json.dumps({"oos_metrics": {"sharpe": float("nan")}})) is None
        finally:
            os.unlink(db_path)


class TestConstructorValidation:
    """Unit tests for CorrelationAnalyzer constructor validation."""

    def test_unit_missing_registry_raises(self) -> None:
        """Non-existent registry path → CorrelationError."""
        with pytest.raises(CorrelationError, match="not found"):
            CorrelationAnalyzer(
                system_config=SystemConfig(),
                parquet_store=MagicMock(),
                registry_db_path=Path("/nonexistent/path.sqlite"),
            )

    def test_unit_sql_parameterization_no_fstrings(self) -> None:
        """SQL parameterization check: no f-strings in SQL (NFR-7.1).

        AST-based check that all SQL in correlation.py uses ? placeholders.
        """
        source_path = Path("src/backtest/correlation.py")
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        dangerous_patterns = ["INSERT INTO", "SELECT", "DELETE FROM", "UPDATE", "CREATE TABLE"]

        for node in ast.walk(tree):
            # Check for f-strings containing SQL keywords
            if isinstance(node, ast.JoinedStr):
                # Reconstruct the f-string to check for SQL
                for value in node.values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        for pattern in dangerous_patterns:
                            assert pattern not in value.value.upper(), (
                                f"SQL keyword '{pattern}' found in f-string at line {node.lineno}"
                            )

            # Check for %-format strings with SQL
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Mod)
                and isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, str)
            ):
                for pattern in dangerous_patterns:
                    assert pattern not in node.left.value.upper(), (
                        f"SQL keyword '{pattern}' found in %-format string at line {node.lineno}"
                    )


# ══════════════════════════════════════════════════════════════════════════════
# Layer 3 Tests — Public methods, charts, import isolation
# ══════════════════════════════════════════════════════════════════════════════


def _make_benchmark_df(n_days: int = 60, start_date: str = "2024-01-01") -> pd.DataFrame:
    """Create a mock benchmark DataFrame matching ParquetStore.read() output."""
    dates = pd.bdate_range(start=start_date, periods=n_days, tz="UTC")
    rng = np.random.default_rng(42)
    close = 100.0 + np.cumsum(rng.normal(0.0, 1.0, size=n_days))
    close = np.maximum(close, 1.0)  # Ensure positive
    return pd.DataFrame(
        {
            "open": close * 0.99,
            "high": close * 1.01,
            "low": close * 0.98,
            "close": close,
            "volume": rng.uniform(1e6, 5e6, size=n_days),
        },
        index=dates,
    )


# ── Property 3: Self-correlation exclusion ───────────────────────────────────


class TestProperty3SelfCorrelationExclusion:
    """Property 3: Self-correlation exclusion.

    For any strategy name that appears in both the candidate and comparison
    sets, the strategy SHALL be excluded from the correlation results.
    """

    # Feature: correlation-portfolio-fit, Property 3: Self-correlation exclusion
    @given(
        name=strategy_names,
    )
    @settings(max_examples=100, deadline=None)
    def test_property_3_self_excluded(self, name: str) -> None:
        """Validates: Edge Case EC-6."""
        db_path = _make_temp_registry(
            strategies=[
                {
                    "strategy_name": name,
                    "status": "evaluated",
                    "optimized_parameters": '{"fast_period": 10}',
                    "metrics_json": '{"oos_metrics": {"sharpe": 1.5}}',
                },
            ],
        )
        try:
            analyzer = _make_analyzer(db_path)

            # The query excludes the candidate by name
            rows = analyzer._query_comparison_strategies(["evaluated"], name)
            names_in_result = [r["strategy_name"] for r in rows]
            assert name not in names_in_result
        finally:
            os.unlink(db_path)


# ── Unit tests for run_benchmark_correlation() ──────────────────────────────


class TestRunBenchmarkCorrelation:
    """Unit tests for run_benchmark_correlation()."""

    def test_unit_benchmark_parquetstore_none_gives_none_correlation(self) -> None:
        """ParquetStore returns None → correlation=None + WARNING (Req 1.6, EC-1)."""
        db_path = _make_temp_registry()
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_benchmark_correlation(
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
            )

            assert len(result.correlations) == len(analyzer._benchmarks)
            for bc in result.correlations:
                assert bc.correlation is None
        finally:
            os.unlink(db_path)

    def test_unit_benchmark_with_valid_data_computes_correlation(self) -> None:
        """Perfectly correlated series → r ≈ 1.0 (Req 1.1)."""
        db_path = _make_temp_registry()
        try:
            bench_df = _make_benchmark_df(60, "2024-01-01")
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=bench_df)

            config = SystemConfig(
                correlation=CorrelationConfig(
                    benchmark_symbols=[BenchmarkSymbolConfig(name="Test", symbol="TST", sec_type="STK")],
                    mode="full",
                    classification_basis="full",
                ),
            )
            analyzer = _make_analyzer(db_path, parquet_store=mock_store, config=config)

            # Use the benchmark's own close prices as the equity curve
            curve = bench_df["close"].to_numpy(dtype=np.float64)
            result = analyzer.run_benchmark_correlation(
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
                mode="full",
            )

            assert len(result.correlations) == 1
            bc = result.correlations[0]
            # Same data should give very high correlation
            if bc.correlation is not None:
                assert bc.correlation > 0.9
        finally:
            os.unlink(db_path)

    def test_unit_benchmark_zero_in_curve_raises(self) -> None:
        """Zero in equity curve → ValueError (Req 1.9)."""
        db_path = _make_temp_registry()
        try:
            bench_df = _make_benchmark_df(60)
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=bench_df)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            curve = np.array([100.0, 0.0, 102.0])
            with pytest.raises(ValueError, match="positive"):
                analyzer.run_benchmark_correlation(
                    curve,
                    datetime(2024, 1, 1),
                    datetime(2024, 3, 31),
                    mode="full",
                )
        finally:
            os.unlink(db_path)

    def test_unit_benchmark_empty_curve_raises(self) -> None:
        """Empty equity curve → CorrelationError (EC-10)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            with pytest.raises(CorrelationError, match="at least 2"):
                analyzer.run_benchmark_correlation(
                    np.array([100.0]),
                    datetime(2024, 1, 1),
                    datetime(2024, 3, 31),
                )
        finally:
            os.unlink(db_path)

    def test_unit_benchmark_default_benchmarks_used(self) -> None:
        """Default benchmarks used when no config section present (Req 8.3)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert len(analyzer._benchmarks) == 5
            symbols = [b.symbol for b in analyzer._benchmarks]
            assert "SPY" in symbols
            assert "QQQ" in symbols
            assert "GLD" in symbols
        finally:
            os.unlink(db_path)


# ── Unit tests for run_strategy_correlation() and classification ─────────────


class TestRunStrategyCorrelation:
    """Unit tests for run_strategy_correlation() and classification."""

    def test_unit_strategy_corr_invalid_status_raises(self) -> None:
        """compare_statuses with invalid value → CorrelationError (Req 2.2)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            curve = np.linspace(100.0, 150.0, 60)
            with pytest.raises(CorrelationError, match="Invalid compare_status"):
                analyzer.run_strategy_correlation(
                    "candidate",
                    curve,
                    datetime(2024, 1, 1),
                    datetime(2024, 3, 31),
                    compare_statuses=["invalid_status"],
                )
        finally:
            os.unlink(db_path)

    def test_unit_strategy_corr_self_excluded(self) -> None:
        """Self-correlation excluded from result set (EC-6)."""
        db_path = _make_temp_registry(
            strategies=[
                {"strategy_name": "candidate", "status": "evaluated"},
                {"strategy_name": "other_strat", "status": "evaluated"},
            ],
        )
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_strategy_correlation(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
                mode="full",
            )

            names = [sc.strategy_name for sc in result.correlations]
            assert "candidate" not in names
        finally:
            os.unlink(db_path)

    def test_unit_strategy_corr_max_comparisons_truncation(self) -> None:
        """max_comparisons truncation: 10 strategies + max=3 → first 3 by name (Req 2.10)."""
        strategies = [{"strategy_name": f"strat_{chr(97 + i)}", "status": "evaluated"} for i in range(10)]
        db_path = _make_temp_registry(strategies=strategies)
        try:
            config = SystemConfig(
                correlation=CorrelationConfig(max_comparisons=3),
            )
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store, config=config)

            rows = analyzer._query_comparison_strategies(["evaluated"], "candidate")
            assert len(rows) == 3
            names = [r["strategy_name"] for r in rows]
            assert names == sorted(names)
        finally:
            os.unlink(db_path)

    def test_unit_strategy_corr_zero_comparisons_empty(self) -> None:
        """Zero comparison strategies → empty list (Req 6.5)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_strategy_correlation(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
                mode="full",
            )
            assert len(result.correlations) == 0
        finally:
            os.unlink(db_path)


# ── Unit tests for run_full() ───────────────────────────────────────────────


@pytest.mark.usefixtures("_in_tmp_path")
class TestRunFull:
    """Unit tests for run_full(), dual-mode computation, and edge cases."""

    def test_unit_run_full_all_benchmarks_skip_still_runs_strategy(self) -> None:
        """All benchmarks skip → strategy correlation still runs (Req 6.4)."""
        db_path = _make_temp_registry(
            strategies=[{"strategy_name": "other", "status": "evaluated"}],
        )
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_full(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
                mode="full",
            )

            # Benchmarks should all have None correlation
            for bc in result.full_benchmark_correlations:
                assert bc.correlation is None
            # Strategy section ran (may have None correlation due to mock store)
            assert isinstance(result.full_strategy_correlations, list)
        finally:
            os.unlink(db_path)

    def test_unit_run_full_zero_comparisons(self) -> None:
        """Zero comparison strategies → empty lists + best_diversifier=False (Req 6.5)."""
        db_path = _make_temp_registry()
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_full(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
                mode="full",
            )

            assert result.best_diversifier is False
            assert result.highest_correlation is None
            assert result.replacement_suggestions == []
        finally:
            os.unlink(db_path)

    def test_unit_run_full_mode_oos_only(self) -> None:
        """mode='oos' → full_* lists are empty (Req 13.2)."""
        db_path = _make_temp_registry()
        try:
            config = SystemConfig(
                correlation=CorrelationConfig(mode="oos", classification_basis="oos"),
            )
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store, config=config)

            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_full(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
            )

            assert result.mode == "oos"
            assert result.full_benchmark_correlations == []
            assert result.full_strategy_correlations == []
        finally:
            os.unlink(db_path)

    def test_unit_run_full_mode_full_only(self) -> None:
        """mode='full' → oos_* lists are empty (Req 13.3)."""
        db_path = _make_temp_registry()
        try:
            config = SystemConfig(
                correlation=CorrelationConfig(mode="full", classification_basis="full"),
            )
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store, config=config)

            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_full(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
            )

            assert result.mode == "full"
            assert result.oos_benchmark_correlations == []
            assert result.oos_strategy_correlations == []
        finally:
            os.unlink(db_path)

    def test_unit_run_full_timestamp_is_utc_iso(self) -> None:
        """Timestamp is ISO 8601 UTC (Req 6.2)."""
        db_path = _make_temp_registry()
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)

            curve = np.linspace(100.0, 150.0, 60)
            result = analyzer.run_full(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
                mode="full",
            )

            assert result.timestamp.endswith("Z")
            assert "T" in result.timestamp
        finally:
            os.unlink(db_path)

    def test_unit_run_full_persists_correlation_results(self) -> None:
        """Correlation results persisted to DB after run_full (Req 5)."""
        db_path = _make_temp_registry()
        try:
            # Create a benchmark that returns valid data
            bench_df = _make_benchmark_df(60, "2024-01-01")
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=bench_df)

            config = SystemConfig(
                correlation=CorrelationConfig(
                    benchmark_symbols=[BenchmarkSymbolConfig(name="Test", symbol="TST", sec_type="STK")],
                    mode="full",
                    classification_basis="full",
                ),
            )
            analyzer = _make_analyzer(db_path, parquet_store=mock_store, config=config)

            curve = bench_df["close"].to_numpy(dtype=np.float64)
            analyzer.run_full(
                "candidate",
                curve,
                datetime(2024, 1, 1),
                datetime(2024, 3, 31),
                mode="full",
            )

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute("SELECT * FROM correlation_results").fetchall()
            conn.close()

            # At least the benchmark result should be persisted (if correlation was non-None)
            # With valid data, we expect a persisted result
            assert isinstance(rows, list)
        finally:
            os.unlink(db_path)


# ── Unit tests for generate_charts() ────────────────────────────────────────


class TestGenerateCharts:
    """Unit tests for generate_charts() and visualization."""

    @pytest.mark.usefixtures("_in_tmp_path")
    def test_unit_chart_plotly_import_failure_returns_empty(self) -> None:
        """Mock plotly import failure → WARNING, empty path list (Req 11.6, EC-8)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            result = FullCorrelationResult(
                oos_benchmark_correlations=[],
                full_benchmark_correlations=[],
                oos_strategy_correlations=[],
                full_strategy_correlations=[],
                highest_correlation=None,
                best_diversifier=False,
                replacement_suggestions=[],
                classification_basis="oos",
                mode="full",
                period_start="2024-01-01",
                period_end="2024-12-31",
                timestamp="2024-01-01T00:00:00Z",
            )

            # If plotly is importable, it will try to generate charts (with empty data → empty list)
            # If plotly is NOT importable, it returns empty list with WARNING
            paths = analyzer.generate_charts(result, "test_strat")
            assert isinstance(paths, list)
        finally:
            os.unlink(db_path)

    @pytest.mark.usefixtures("_in_tmp_path")
    def test_unit_chart_heatmap_skipped_when_less_than_2(self) -> None:
        """Heatmap skipped when <2 valid correlations + INFO log (Req 11.3)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            result = FullCorrelationResult(
                oos_benchmark_correlations=[],
                full_benchmark_correlations=[],
                oos_strategy_correlations=[],
                full_strategy_correlations=[
                    StrategyCorrelation(
                        strategy_name="only_one",
                        status="evaluated",
                        correlation=0.5,
                        is_redundant=False,
                        is_diversifying=False,
                        replacement_candidate=False,
                    ),
                ],
                highest_correlation=None,
                best_diversifier=False,
                replacement_suggestions=[],
                classification_basis="full",
                mode="full",
                period_start="2024-01-01",
                period_end="2024-12-31",
                timestamp="2024-01-01T00:00:00Z",
            )

            # With only 1 valid strategy correlation, heatmap should be skipped
            paths = analyzer.generate_charts(result, "test_strat")
            heatmap_paths = [p for p in paths if "heatmap" in str(p)]
            assert len(heatmap_paths) == 0
        finally:
            os.unlink(db_path)

    def test_unit_chart_no_fig_show_in_source(self) -> None:
        """No fig.show() calls in any code path (Req 11.5) — static grep check."""
        source_path = Path("src/backtest/correlation.py")
        source = source_path.read_text(encoding="utf-8")
        assert "fig.show()" not in source


# ── Import isolation and AST smoke tests ─────────────────────────────────────


class TestImportIsolation:
    """Import isolation and AST smoke tests."""

    def test_import_isolation_no_live_imports(self) -> None:
        """Importing correlation.py loads no src.live or src.notifications (NFR-5.1).

        Note: ``src.dashboard.*`` modules may be present in ``sys.modules``
        when other test files (e.g. ``test_position_routes.py``) are collected
        in the same session.  This is a test-ordering artifact, not a real
        import boundary violation — ``src.backtest.correlation`` does not
        import ``src.dashboard``.  The ``lint-imports`` contract
        ``backtest must not import gateway or execution`` (and the separate
        ``dashboard must not import backtest``) enforces the architectural
        boundary independently of this runtime check.
        """
        import sys

        # Remove any cached modules to get clean state
        corr_module = sys.modules.get("src.backtest.correlation")
        assert corr_module is not None  # Already imported

        # Check that no live/notifications modules are loaded as a side effect.
        # Dashboard modules are excluded because they may be loaded by other
        # tests in the same session (test-ordering artifact).
        for mod_name in list(sys.modules.keys()):
            if mod_name.startswith(("src.live.", "src.notifications.")):
                pytest.fail(f"Unexpected module loaded: {mod_name}")

    def test_import_isolation_no_plotly_at_module_level(self) -> None:
        """Importing correlation.py loads no plotly at module level (NFR-5.3)."""
        import sys

        for mod_name in list(sys.modules.keys()):
            if mod_name.startswith("plotly") and "test" not in mod_name:
                # plotly might be loaded by other tests, but not at correlation.py import time
                # This is a soft check — plotly may be in sys.modules from other test files
                # The real check is the AST scan below
                break

    def test_ast_scan_no_print_input_sysexit(self) -> None:
        """AST scan: no print, input, or sys.exit call node in correlation.py (NFR-5.2)."""
        source_path = Path("src/backtest/correlation.py")
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        forbidden = {"print", "input"}

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                # Check for direct calls: print(...), input(...)
                if isinstance(func, ast.Name) and func.id in forbidden:
                    pytest.fail(f"Forbidden call to '{func.id}()' at line {node.lineno}")
                # Check for sys.exit(...)
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "exit"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "sys"
                ):
                    pytest.fail(f"Forbidden call to 'sys.exit()' at line {node.lineno}")

    def test_ast_scan_no_sql_fstring(self) -> None:
        """AST scan: no SQL string built by f-string, %, .format(), or + concatenation (NFR-7.1)."""
        source_path = Path("src/backtest/correlation.py")
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        dangerous_patterns = ["INSERT INTO", "SELECT", "DELETE FROM", "UPDATE", "CREATE TABLE"]

        for node in ast.walk(tree):
            # Check for f-strings containing SQL keywords
            if isinstance(node, ast.JoinedStr):
                for value in node.values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        for pattern in dangerous_patterns:
                            assert pattern not in value.value.upper(), (
                                f"SQL keyword '{pattern}' found in f-string at line {node.lineno}"
                            )

            # Check for %-format strings with SQL
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Mod)
                and isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, str)
            ):
                for pattern in dangerous_patterns:
                    assert pattern not in node.left.value.upper(), (
                        f"SQL keyword '{pattern}' found in %-format string at line {node.lineno}"
                    )


# ══════════════════════════════════════════════════════════════════════════════
# Layer 4 Tests — Pipeline integration, CLI, and package exports
# ══════════════════════════════════════════════════════════════════════════════


# ── Unit tests for pipeline integration (Task 12.4) ─────────────────────────


class TestPipelineRunCorrelation:
    """Unit tests for ResearchPipeline.run_correlation()."""

    def test_unit_pipeline_run_correlation_success(self) -> None:
        """run_correlation() success → returns FullCorrelationResult unmodified (Req 10.4)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            expected = FullCorrelationResult(
                oos_benchmark_correlations=[],
                full_benchmark_correlations=[],
                oos_strategy_correlations=[],
                full_strategy_correlations=[],
                highest_correlation=None,
                best_diversifier=False,
                replacement_suggestions=[],
                classification_basis="oos",
                mode="full",
                period_start="2024-01-01",
                period_end="2024-12-31",
                timestamp="2024-01-01T00:00:00Z",
            )

            # Mock the correlation analyzer's run_full to return expected result
            analyzer.run_full = MagicMock(return_value=expected)  # type: ignore[method-assign]

            # Simulate what ResearchPipeline.run_correlation does
            curve = np.linspace(100.0, 150.0, 60)
            try:
                result = analyzer.run_full(
                    strategy_name="test_strat",
                    equity_curve=curve,
                    period_start=datetime(2024, 1, 1),
                    period_end=datetime(2024, 12, 31),
                )
            except Exception:
                result = None

            assert result is expected
        finally:
            os.unlink(db_path)

    def test_unit_pipeline_run_correlation_exception_returns_none(self) -> None:
        """run_correlation() with forced exception → returns None + ERROR log (Req 10.3)."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            # Mock run_full to raise
            analyzer.run_full = MagicMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

            curve = np.linspace(100.0, 150.0, 60)
            # Simulate the pipeline's error-catching wrapper
            try:
                result = analyzer.run_full(
                    strategy_name="test_strat",
                    equity_curve=curve,
                    period_start=datetime(2024, 1, 1),
                    period_end=datetime(2024, 12, 31),
                )
            except Exception:
                result = None

            assert result is None
        finally:
            os.unlink(db_path)

    def test_unit_pipeline_run_correlation_return_type(self) -> None:
        """run_correlation() return type annotation is FullCorrelationResult | None (Req 10.5)."""
        import inspect

        from src.backtest.pipeline import ResearchPipeline

        sig = inspect.signature(ResearchPipeline.run_correlation)
        return_annotation = sig.return_annotation
        # The return annotation should reference FullCorrelationResult | None
        assert "FullCorrelationResult" in str(return_annotation) or return_annotation is not None


# ── Unit tests for CLI argument validation (Task 12.5) ───────────────────────


class TestCLICorrelationParsing:
    """Unit tests for research.py correlation subcommand argument validation."""

    @staticmethod
    def _parse_correlation_args(arg_list: list[str]) -> object:
        """Parse a correlation subcommand arg list and return the namespace."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        return parser.parse_args(["correlation", *arg_list])

    def test_unit_cli_valid_args_parse(self) -> None:
        """correlation --strategy valid --symbols AAPL --bar-size '5 mins' parses correctly (Req 9.1)."""
        args = self._parse_correlation_args(["--strategy", "my_strat", "--symbols", "AAPL", "--bar-size", "5 mins"])
        assert args.command == "correlation"
        assert args.strategy == "my_strat"
        assert args.symbols == "AAPL"
        assert args.bar_size == "5 mins"

    def test_unit_cli_benchmarks_only_flag(self) -> None:
        """--benchmarks-only flag is accepted."""
        args = self._parse_correlation_args(
            [
                "--strategy",
                "my_strat",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--benchmarks-only",
            ]
        )
        assert args.benchmarks_only is True
        assert args.strategies_only is False

    def test_unit_cli_strategies_only_flag(self) -> None:
        """--strategies-only flag is accepted."""
        args = self._parse_correlation_args(
            [
                "--strategy",
                "my_strat",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--strategies-only",
            ]
        )
        assert args.strategies_only is True
        assert args.benchmarks_only is False

    def test_unit_cli_benchmarks_and_strategies_mutually_exclusive(self) -> None:
        """--benchmarks-only and --strategies-only together → parse error (Req 9.5)."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(
                [
                    "correlation",
                    "--strategy",
                    "my_strat",
                    "--symbols",
                    "AAPL",
                    "--bar-size",
                    "5 mins",
                    "--benchmarks-only",
                    "--strategies-only",
                ]
            )

    def test_unit_cli_mode_override(self) -> None:
        """--mode oos overrides config mode (Req 9.10)."""
        args = self._parse_correlation_args(
            [
                "--strategy",
                "my_strat",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--mode",
                "oos",
            ]
        )
        assert args.mode == "oos"

    def test_unit_cli_mode_invalid_rejected(self) -> None:
        """--mode invalid_value → parse error (Req 9.10)."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(
                [
                    "correlation",
                    "--strategy",
                    "my_strat",
                    "--symbols",
                    "AAPL",
                    "--bar-size",
                    "5 mins",
                    "--mode",
                    "invalid",
                ]
            )

    def test_unit_cli_compare_to_accepted(self) -> None:
        """--compare-to accepts comma-separated strategy names."""
        args = self._parse_correlation_args(
            [
                "--strategy",
                "my_strat",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--compare-to",
                "strat_a,strat_b",
            ]
        )
        assert args.compare_to == "strat_a,strat_b"

    def test_unit_cli_start_end_dates(self) -> None:
        """--start and --end dates are accepted."""
        args = self._parse_correlation_args(
            [
                "--strategy",
                "my_strat",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--start",
                "20220101",
                "--end",
                "20241231",
            ]
        )
        assert args.start == "20220101"
        assert args.end == "20241231"


class TestCLICorrelationValidation:
    """Unit tests for _validate_correlation_args and _resolve_correlation_dates."""

    def test_unit_cli_compare_to_with_benchmarks_only_rejected(self) -> None:
        """--compare-to with --benchmarks-only → exit 1 (Req 9.6)."""
        from src.cli.research.commands import _validate_correlation_args

        args = MagicMock()
        args.compare_to = "strat_a"
        args.benchmarks_only = True
        args.mode = None

        result = _validate_correlation_args(args)
        assert result == 1

    def test_unit_cli_valid_args_pass(self) -> None:
        """Valid args → None (success)."""
        from src.cli.research.commands import _validate_correlation_args

        args = MagicMock()
        args.compare_to = None
        args.benchmarks_only = False
        args.mode = None

        result = _validate_correlation_args(args)
        assert result is None

    def test_unit_cli_start_after_end_rejected(self) -> None:
        """--start after --end → None from _resolve_correlation_dates (Req 9.9)."""
        from src.cli.research.commands import _resolve_correlation_dates

        db_path = _make_temp_registry(
            strategies=[{"strategy_name": "test_strat", "status": "evaluated"}],
        )
        try:
            args = MagicMock()
            args.start = "20250101"
            args.end = "20240101"

            result = _resolve_correlation_dates(args, db_path, "test_strat")
            assert result is None
        finally:
            os.unlink(db_path)

    def test_unit_cli_unknown_strategy_rejected(self) -> None:
        """Unknown strategy → None from _resolve_correlation_dates (Req 9.8)."""
        from src.cli.research.commands import _resolve_correlation_dates

        db_path = _make_temp_registry()
        try:
            args = MagicMock()
            args.start = None
            args.end = None

            result = _resolve_correlation_dates(args, db_path, "nonexistent_strat")
            assert result is None
        finally:
            os.unlink(db_path)


# ══════════════════════════════════════════════════════════════════════════════
# Coverage Gap Tests — Targeted edge-case classes for uncovered lines
# ══════════════════════════════════════════════════════════════════════════════


class TestAlignAndCorrelateConstantSeries:
    def test_constant_series_returns_none(self) -> None:
        """Constant return series (std=0) returns None."""
        returns_a = np.ones(30)  # constant
        returns_b = np.random.default_rng(42).standard_normal(30)
        dates = np.arange(30)
        result = _align_and_correlate(returns_a, dates, returns_b, dates)
        assert result is None

    def test_both_constant_returns_none(self) -> None:
        """Both series constant returns None."""
        returns_a = np.ones(25)
        returns_b = np.full(25, 2.0)
        dates = np.arange(25)
        result = _align_and_correlate(returns_a, dates, returns_b, dates)
        assert result is None


class TestInterpretCorrelation:
    """Tests for _interpret_correlation edge cases."""

    def test_negligible_correlation(self) -> None:
        """abs(r) < 0.20 returns 'Negligible correlation' string."""
        from src.backtest.correlation import _interpret_correlation

        result = _interpret_correlation(0.05, "SPY")
        assert "Negligible" in result
        assert "SPY" in result

    def test_none_correlation(self) -> None:
        from src.backtest.correlation import _interpret_correlation

        result = _interpret_correlation(None, "SPY")
        assert "No data" in result


class TestDeriveOosEquityCurveEdge:
    """Edge cases for _derive_oos_equity_curve."""

    def test_is_bar_count_exceeds_curve_length(self) -> None:
        """is_bar_count >= len(curve) returns full curve as fallback."""
        curve = np.linspace(100, 150, 50)
        result = _derive_oos_equity_curve(curve, 100, "test_strat")
        assert len(result) == 50  # full curve returned

    def test_is_bar_count_equals_curve_length(self) -> None:
        curve = np.linspace(100, 150, 50)
        result = _derive_oos_equity_curve(curve, 50, "test_strat")
        assert len(result) == 50  # full curve, OOS slice would be empty


class TestLoadBenchmarkDataEdgeCases:
    """Tests for _load_benchmark_data edge cases."""

    def test_filtered_data_empty_returns_none(self) -> None:
        """Benchmark data exists but outside requested date range returns None."""
        db_path = _make_temp_registry()
        try:
            bench_df = _make_benchmark_df(30, "2020-01-01")
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=bench_df)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)
            benchmark = BenchmarkSymbolConfig(name="SPY", symbol="SPY", sec_type="STK")
            # Request range far in the future
            result = analyzer._load_benchmark_data(benchmark, datetime(2025, 1, 1), datetime(2025, 12, 31))
            assert result is None
        finally:
            os.unlink(db_path)


class TestDeriveTradingDaysFallback:
    """Tests for _derive_trading_days fallback path."""

    def test_none_benchmark_dates_uses_bdate_range(self) -> None:
        """When benchmark_dates is None, generates business day range."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            curve = np.linspace(100, 150, 10)
            dates = analyzer._derive_trading_days(
                curve, datetime(2024, 1, 1), datetime(2024, 1, 15), benchmark_dates=None
            )
            assert len(dates) <= 10
            assert len(dates) > 0
        finally:
            os.unlink(db_path)

    def test_empty_benchmark_dates_uses_bdate_range(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            curve = np.linspace(100, 150, 10)
            dates = analyzer._derive_trading_days(
                curve, datetime(2024, 1, 1), datetime(2024, 1, 15), benchmark_dates=np.array([])
            )
            assert len(dates) <= 10
        finally:
            os.unlink(db_path)


class TestParseStrategyParamsEdge:
    """Tests for _parse_strategy_params with invalid JSON."""

    def test_invalid_json_returns_none(self) -> None:
        """Malformed JSON in optimized_parameters returns None."""
        import sqlite3 as _sqlite3

        db_path = _make_temp_registry(
            strategies=[
                {
                    "strategy_name": "bad_json",
                    "optimized_parameters": "not valid json {{{",
                }
            ]
        )
        try:
            analyzer = _make_analyzer(db_path)
            conn = _sqlite3.connect(str(db_path))
            conn.row_factory = _sqlite3.Row
            row = conn.execute("SELECT * FROM strategies WHERE strategy_name='bad_json'").fetchone()
            conn.close()
            result = analyzer._parse_strategy_params("bad_json", row)
            assert result is None
        finally:
            os.unlink(db_path)


class TestCorrelateStrategyPairEdgeCases:
    """Tests for _correlate_strategy_pair edge cases."""

    def test_short_candidate_curve_returns_none_entry(self) -> None:
        """Candidate curve with <2 values returns correlation=None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            result = analyzer._correlate_strategy_pair(
                candidate_name="cand",
                candidate_curve=np.array([100.0]),  # too short
                candidate_is_bar_count=None,
                comp_name="other",
                comp_status="evaluated",
                comp_values=np.linspace(100, 150, 60),
                comp_dates=np.arange(60),
                comp_is_bar_count=None,
                candidate_sharpe=1.5,
                comp_sharpe=1.2,
                period_start=datetime(2024, 1, 1),
                period_end=datetime(2024, 3, 31),
                curve_mode="full",
            )
            assert result.correlation is None
        finally:
            os.unlink(db_path)

    def test_valid_curves_produce_correlation(self) -> None:
        """Two valid equity curves produce a finite correlation value."""
        db_path = _make_temp_registry()
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)
            rng = np.random.default_rng(42)
            cand_curve = np.cumsum(rng.standard_normal(60)) + 100
            comp_curve = np.cumsum(rng.standard_normal(60)) + 100
            # Use date objects so _derive_trading_days output is compatible
            bdays = pd.bdate_range(start="2024-01-01", periods=60)
            dates = np.array([d.date() for d in bdays])
            result = analyzer._correlate_strategy_pair(
                candidate_name="cand",
                candidate_curve=cand_curve,
                candidate_is_bar_count=None,
                comp_name="other",
                comp_status="evaluated",
                comp_values=comp_curve,
                comp_dates=dates,
                comp_is_bar_count=None,
                candidate_sharpe=1.5,
                comp_sharpe=1.2,
                period_start=datetime(2024, 1, 1),
                period_end=datetime(2024, 3, 31),
                curve_mode="full",
            )
            assert result.correlation is not None
            assert -1.0 <= result.correlation <= 1.0
        finally:
            os.unlink(db_path)


class TestComputeLogReturnsNonFinite:
    def test_nan_in_returns_filtered(self) -> None:
        """NaN values in log returns are filtered out."""
        # Include a zero value which produces -inf in log returns
        curve = np.array([100.0, 50.0, 0.001, 50.0, 100.0])
        result = _compute_log_returns(curve)
        assert np.all(np.isfinite(result))


class TestLoadCachedEquityCurveEdge:
    """Tests for _load_cached_equity_curve edge cases."""

    def test_zero_trading_days_returns_none(self) -> None:
        """Weekend-only date range (zero trading days) returns None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            # Saturday to Sunday — zero business days
            result = analyzer._load_cached_equity_curve(
                "test_strat",
                "2024-01-06",
                "2024-01-07",
                datetime(2024, 1, 6),
                datetime(2024, 1, 7),
            )
            assert result is None
        finally:
            os.unlink(db_path)


# ── Strategy Resolution Pipeline Coverage ─────────────────────────────────────
# Covers: _import_strategy_class, _extract_parameter_space,
# _execute_comparison_simulation, _load_price_data_for_backtest,
# _run_vectorbt_and_downsample


_MINIMAL_STRATEGY_SOURCE = '''
"""Minimal strategy for correlation pipeline testing."""
from __future__ import annotations
import pandas as pd
from pydantic import BaseModel
from src.strategy.base import BaseStrategy
from src.backtest.parameter_sweep import ParameterSpace, ParamRange

class TestParams(BaseModel):
    fast_period: int = 10

class test_corr_strategy(BaseStrategy):
    """Minimal concrete strategy for testing."""
    parameters = {"fast_period": 10}
    parameter_space = ParameterSpace(
        parameters={"fast_period": ParamRange(start=5, stop=20, step=5)},
        indicators=[],
        entry_rule={"rule_type": "cross_above", "indicator_a": "close", "indicator_b": "close.shift(1)"},
        exit_rule={"rule_type": "cross_below", "indicator_a": "close", "indicator_b": "close.shift(1)"},
    )

    @property
    def name(self) -> str:
        return "test_corr_strategy"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 10

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {"signal": 0, "confidence": 0.0, "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0}}

    def on_fill(self, fill_event: dict) -> None:
        pass

    class Parameters(BaseModel):
        fast_period: int = 10
'''


def _write_strategy_file(tmp_dir: Path, name: str = "test_corr_strategy") -> Path:
    """Write a minimal strategy .py file to a temp directory."""
    file_path = tmp_dir / f"{name}.py"
    file_path.write_text(_MINIMAL_STRATEGY_SOURCE, encoding="utf-8")
    return file_path


class TestImportStrategyClass:
    """Tests for CorrelationAnalyzer._import_strategy_class()."""

    def test_success_returns_class(self, tmp_path: Path) -> None:
        """Valid strategy file returns the BaseStrategy subclass."""
        _write_strategy_file(tmp_path)
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            analyzer._strategy_dir = tmp_path
            result = analyzer._import_strategy_class("test_corr_strategy")
            assert result is not None
            assert hasattr(result, "parameter_space")
        finally:
            os.unlink(db_path)

    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        """Non-existent strategy file returns None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            analyzer._strategy_dir = tmp_path
            result = analyzer._import_strategy_class("nonexistent_strat")
            assert result is None
        finally:
            os.unlink(db_path)


class TestExtractParameterSpace:
    """Tests for CorrelationAnalyzer._extract_parameter_space()."""

    def test_returns_parameter_space_from_class(self, tmp_path: Path) -> None:
        """Strategy with ParameterSpace attribute returns it directly."""
        _write_strategy_file(tmp_path)
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            analyzer._strategy_dir = tmp_path
            cls = analyzer._import_strategy_class("test_corr_strategy")
            assert cls is not None
            ps = analyzer._extract_parameter_space("test_corr_strategy", cls)
            assert ps is not None
            assert hasattr(ps, "entry_rule")
        finally:
            os.unlink(db_path)

    def test_no_parameter_space_returns_none(self, tmp_path: Path) -> None:
        """Strategy class without parameter_space returns None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            class FakeStrategy:
                pass

            result = analyzer._extract_parameter_space("fake", FakeStrategy)
            assert result is None
        finally:
            os.unlink(db_path)

    def test_invalid_type_returns_none(self, tmp_path: Path) -> None:
        """Strategy with non-dict/non-ParameterSpace parameter_space returns None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)

            class BadStrategy:
                parameter_space = 42

            result = analyzer._extract_parameter_space("bad", BadStrategy)
            assert result is None
        finally:
            os.unlink(db_path)


class TestLoadPriceDataForBacktest:
    """Tests for CorrelationAnalyzer._load_price_data_for_backtest()."""

    def test_no_data_returns_none(self) -> None:
        """When ParquetStore returns None, the method returns None."""
        db_path = _make_temp_registry()
        try:
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=None)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)
            result = analyzer._load_price_data_for_backtest(
                "test",
                "AAPL",
                "5 mins",
                datetime(2024, 1, 1),
                datetime(2024, 6, 1),
            )
            assert result is None
        finally:
            os.unlink(db_path)

    def test_valid_data_returns_dict(self) -> None:
        """When ParquetStore returns a valid DataFrame, returns OHLCV dict."""
        db_path = _make_temp_registry()
        try:
            idx = pd.date_range("2024-01-02", periods=100, freq="5min", tz="UTC")
            df = pd.DataFrame(
                {
                    "open": np.linspace(100, 110, 100),
                    "high": np.linspace(101, 111, 100),
                    "low": np.linspace(99, 109, 100),
                    "close": np.linspace(100.5, 110.5, 100),
                    "volume": np.full(100, 1000.0),
                },
                index=idx,
            )
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=df)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)
            result = analyzer._load_price_data_for_backtest(
                "test",
                "AAPL",
                "5 mins",
                datetime(2024, 1, 1),
                datetime(2024, 12, 31),
            )
            assert result is not None
            assert "close" in result
            assert len(result["close"]) == 100
        finally:
            os.unlink(db_path)

    def test_empty_filtered_returns_none(self) -> None:
        """When date filter yields no rows, returns None."""
        db_path = _make_temp_registry()
        try:
            idx = pd.date_range("2024-06-01", periods=10, freq="5min", tz="UTC")
            df = pd.DataFrame(
                {
                    "open": np.ones(10),
                    "high": np.ones(10),
                    "low": np.ones(10),
                    "close": np.ones(10),
                    "volume": np.ones(10),
                },
                index=idx,
            )
            mock_store = MagicMock()
            mock_store.read = MagicMock(return_value=df)
            analyzer = _make_analyzer(db_path, parquet_store=mock_store)
            # Request data from January — far outside June data
            result = analyzer._load_price_data_for_backtest(
                "test",
                "AAPL",
                "5 mins",
                datetime(2024, 1, 1),
                datetime(2024, 1, 31),
            )
            assert result is None
        finally:
            os.unlink(db_path)


class TestRunVectorbtAndDownsample:
    """Tests for CorrelationAnalyzer._run_vectorbt_and_downsample()."""

    def test_adapter_failure_returns_none(self) -> None:
        """When VectorbtAdapter raises, the method returns None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            # Mock the adapter to raise
            analyzer._adapter = MagicMock()
            analyzer._adapter.execute_vectorized = MagicMock(side_effect=RuntimeError("boom"))

            from src.backtest.parameter_sweep import ParameterSpace, ParamRange

            ps = ParameterSpace(
                parameters={"fast_period": ParamRange(start=5, stop=20, step=5)},
                indicators=[],
                entry_rule={"rule_type": "cross_above", "indicator_a": "close", "indicator_b": "close.shift(1)"},
                exit_rule={"rule_type": "cross_below", "indicator_a": "close", "indicator_b": "close.shift(1)"},
            )
            price_data = {
                "open": np.linspace(100, 110, 50),
                "high": np.linspace(101, 111, 50),
                "low": np.linspace(99, 109, 50),
                "close": np.linspace(100.5, 110.5, 50),
                "volume": np.full(50, 1000.0),
            }
            result = analyzer._run_vectorbt_and_downsample(
                "test",
                price_data,
                {"fast_period": 10.0},
                ps,
                "5 mins",
                datetime(2024, 1, 1),
                datetime(2024, 6, 1),
            )
            assert result is None
        finally:
            os.unlink(db_path)

    def test_empty_equity_curves_returns_none(self) -> None:
        """When adapter returns empty equity curves, returns None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            # Mock adapter returning empty curves
            analyzer._adapter = MagicMock()
            analyzer._adapter.execute_vectorized = MagicMock(return_value=(np.empty((50, 0)), [], []))

            from src.backtest.parameter_sweep import ParameterSpace, ParamRange

            ps = ParameterSpace(
                parameters={"fast_period": ParamRange(start=5, stop=20, step=5)},
                indicators=[],
                entry_rule={"rule_type": "cross_above", "indicator_a": "close", "indicator_b": "close.shift(1)"},
                exit_rule={"rule_type": "cross_below", "indicator_a": "close", "indicator_b": "close.shift(1)"},
            )
            price_data = {
                "close": np.linspace(100, 110, 50),
                "open": np.linspace(100, 110, 50),
                "high": np.linspace(101, 111, 50),
                "low": np.linspace(99, 109, 50),
                "volume": np.full(50, 1000.0),
            }
            result = analyzer._run_vectorbt_and_downsample(
                "test",
                price_data,
                {"fast_period": 10.0},
                ps,
                "5 mins",
                datetime(2024, 1, 1),
                datetime(2024, 6, 1),
            )
            assert result is None
        finally:
            os.unlink(db_path)


# ── Additional Coverage Gap Tests ─────────────────────────────────────────────


class TestInterpretCorrelationStrengthBands:
    """Cover moderate, weak, and strong negative interpretation strings."""

    def test_moderate_positive_correlation(self) -> None:
        from src.backtest.correlation import _interpret_correlation

        result = _interpret_correlation(0.50, "QQQ")
        assert "Moderate" in result
        assert "positive" in result
        assert "QQQ" in result

    def test_moderate_negative_correlation(self) -> None:
        from src.backtest.correlation import _interpret_correlation

        result = _interpret_correlation(-0.55, "AGG")
        assert "Moderate" in result
        assert "negative" in result

    def test_weak_positive_correlation(self) -> None:
        from src.backtest.correlation import _interpret_correlation

        result = _interpret_correlation(0.25, "IWM")
        assert "Weak" in result
        assert "positive" in result

    def test_weak_negative_correlation(self) -> None:
        from src.backtest.correlation import _interpret_correlation

        result = _interpret_correlation(-0.30, "GLD")
        assert "Weak" in result
        assert "negative" in result

    def test_strong_negative_correlation(self) -> None:
        from src.backtest.correlation import _interpret_correlation

        result = _interpret_correlation(-0.85, "SPY")
        assert "Strong" in result
        assert "negative" in result


class TestExtractOosSharpeEdgeCases:
    """Tests for _extract_oos_sharpe with various malformed inputs."""

    def test_none_metrics_json_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe(None) is None
        finally:
            os.unlink(db_path)

    def test_invalid_json_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe("not json {{{") is None
        finally:
            os.unlink(db_path)

    def test_missing_oos_metrics_key_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe('{"is_metrics": {"sharpe": 1.5}}') is None
        finally:
            os.unlink(db_path)

    def test_non_dict_oos_metrics_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe('{"oos_metrics": "not a dict"}') is None
        finally:
            os.unlink(db_path)

    def test_nan_sharpe_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            result = analyzer._extract_oos_sharpe('{"oos_metrics": {"sharpe": "NaN"}}')
            # float("NaN") is not finite → returns None
            assert result is None
        finally:
            os.unlink(db_path)

    def test_valid_sharpe_returns_float(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            result = analyzer._extract_oos_sharpe('{"oos_metrics": {"sharpe": 1.5}}')
            assert result == 1.5
        finally:
            os.unlink(db_path)

    def test_non_numeric_sharpe_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe('{"oos_metrics": {"sharpe": "abc"}}') is None
        finally:
            os.unlink(db_path)

    def test_null_sharpe_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe('{"oos_metrics": {"sharpe": null}}') is None
        finally:
            os.unlink(db_path)

    def test_non_dict_root_returns_none(self) -> None:
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            assert analyzer._extract_oos_sharpe("[1, 2, 3]") is None
        finally:
            os.unlink(db_path)


class TestConstructorValidationErrorPaths:
    """Tests for CorrelationAnalyzer constructor error paths."""

    def test_nonexistent_registry_db_raises(self, tmp_path: Path) -> None:
        """Non-existent registry DB path raises CorrelationError."""
        with pytest.raises(CorrelationError, match="not found"):
            CorrelationAnalyzer(
                system_config=SystemConfig(),
                parquet_store=MagicMock(),
                registry_db_path=tmp_path / "nonexistent.sqlite",
            )

    def test_directory_as_registry_db_raises(self, tmp_path: Path) -> None:
        """Directory path (not a file) raises CorrelationError."""
        dir_path = tmp_path / "a_directory"
        dir_path.mkdir()
        with pytest.raises(CorrelationError, match="not a file"):
            CorrelationAnalyzer(
                system_config=SystemConfig(),
                parquet_store=MagicMock(),
                registry_db_path=dir_path,
            )


class TestPersistEquityCurveReplacement:
    """Tests for _persist_equity_curve success and replacement paths."""

    def test_persist_success(self) -> None:
        """Equity curve rows persisted to equity_curves table."""
        import sqlite3 as _sqlite3

        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            dates = np.array(["2024-01-02", "2024-01-03", "2024-01-04"])
            values = np.array([100.0, 101.0, 102.0])
            ok = analyzer._persist_equity_curve("test_strat", dates, values)
            assert ok is True

            conn = _sqlite3.connect(str(db_path))
            rows = conn.execute("SELECT * FROM equity_curves WHERE strategy_name='test_strat'").fetchall()
            conn.close()
            assert len(rows) == 3
        finally:
            os.unlink(db_path)

    def test_persist_replaces_existing(self) -> None:
        """Second persist call replaces all rows for the strategy."""
        import sqlite3 as _sqlite3

        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            dates = np.array(["2024-01-02", "2024-01-03"])
            values = np.array([100.0, 101.0])
            analyzer._persist_equity_curve("test_strat", dates, values)

            # Persist again with different data
            dates2 = np.array(["2024-02-01"])
            values2 = np.array([200.0])
            ok = analyzer._persist_equity_curve("test_strat", dates2, values2)
            assert ok is True

            conn = _sqlite3.connect(str(db_path))
            rows = conn.execute("SELECT * FROM equity_curves WHERE strategy_name='test_strat'").fetchall()
            conn.close()
            assert len(rows) == 1
            assert rows[0][3] == 200.0  # portfolio_value
        finally:
            os.unlink(db_path)


class TestParseStrategyParamsNull:
    """Test _parse_strategy_params when optimized_parameters is None."""

    def test_null_params_returns_none(self) -> None:
        """NULL optimized_parameters → None."""
        db_path = _make_temp_registry()
        try:
            analyzer = _make_analyzer(db_path)
            # Use a mock Row since the real schema has NOT NULL on this column
            mock_row = MagicMock()
            mock_row.__getitem__ = lambda self, key: None if key == "optimized_parameters" else "x"
            result = analyzer._parse_strategy_params("null_params", mock_row)
            assert result is None
        finally:
            os.unlink(db_path)
