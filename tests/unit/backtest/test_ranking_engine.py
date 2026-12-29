"""Property tests for RankingEngine.

Validates: Requirements 7.2, 7.3, 7.4, 7.5, 7.6
Properties tested:
- Property 11: Normalization Produces Valid Range [0, 1]
- Property 12: Polarity Correction Inverts Ranking Direction
- Property 13: Composite Score Is Dot Product
- Property 14: Ranking Is Descending by Composite Score
- Property 15: Zero-Weight Metric Exclusion
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest.parameter_sweep import (
    MetricWeights,
    RankingEngine,
    SweepConfig,
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _default_engine() -> RankingEngine:
    return RankingEngine(SweepConfig())


def _engine_with_weights(**kwargs: float) -> RankingEngine:
    weights = MetricWeights(**kwargs)
    config = SweepConfig(metrics=weights)
    return RankingEngine(config)


# ── Property 11: Normalization Produces Valid Range ───────────────────────────


class TestNormalization:
    def test_basic_normalization(self) -> None:
        engine = _default_engine()
        values = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        result = engine._normalize_min_max(values)
        assert math.isclose(result[0], 0.0)
        assert math.isclose(result[-1], 1.0)

    def test_all_identical_normalizes_to_zero(self) -> None:
        engine = _default_engine()
        values = np.array([5.0, 5.0, 5.0])
        result = engine._normalize_min_max(values)
        assert all(v == 0.0 for v in result)

    def test_nan_values_preserved(self) -> None:
        engine = _default_engine()
        values = np.array([1.0, float("nan"), 3.0])
        result = engine._normalize_min_max(values)
        assert math.isclose(result[0], 0.0)
        assert math.isnan(result[1])
        assert math.isclose(result[2], 1.0)

    @given(
        data=st.lists(
            st.floats(min_value=-1000.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
            min_size=2,
            max_size=50,
        ),
    )
    @settings(max_examples=100)
    def test_property_normalized_in_zero_one(self, data: list[float]) -> None:
        """All finite normalized values are in [0.0, 1.0]."""
        engine = _default_engine()
        values = np.array(data, dtype=np.float64)
        result = engine._normalize_min_max(values)
        for v in result:
            if math.isfinite(v):
                assert -1e-12 <= v <= 1.0 + 1e-12


# ── Property 12: Polarity Correction ─────────────────────────────────────────


class TestPolarity:
    def test_negative_polarity_inverts(self) -> None:
        engine = _default_engine()
        values = np.array([10.0, 5.0, 2.0])
        result = engine._apply_polarity("avg_winner_duration", values)
        expected = np.array([-10.0, -5.0, -2.0])
        np.testing.assert_allclose(result, expected)

    def test_positive_polarity_preserves(self) -> None:
        engine = _default_engine()
        values = np.array([1.0, 2.0, 3.0])
        result = engine._apply_polarity("sharpe", values)
        np.testing.assert_allclose(result, values)

    def test_positive_polarity_preserves_max_drawdown(self) -> None:
        """max_drawdown uses 'positive' polarity — values pass through unchanged."""
        engine = _default_engine()
        values = np.array([-0.30, -0.20, -0.10])
        result = engine._apply_polarity("max_drawdown", values)
        np.testing.assert_allclose(result, values)

    def test_max_drawdown_polarity_ranking(self) -> None:
        """With 'positive' polarity for max_drawdown (negative values where
        less-negative = better), the least-negative value ranks highest.

        max_drawdown returns negative values: -0.05 (5% loss) is better than
        -0.30 (30% loss). Since polarity is 'positive' (higher raw value = better),
        -0.05 > -0.30, so -0.05 correctly receives the highest normalized score.
        """
        engine = _engine_with_weights(
            sharpe=0.0, sortino=0.0, max_drawdown=1.0, calmar=0.0, win_rate=0.0, profit_factor=0.0
        )
        metrics = [
            {"max_drawdown": -0.05},  # 5% loss — better (less negative)
            {"max_drawdown": -0.30},  # 30% loss — worse (more negative)
        ]
        ranked = engine.rank(metrics)
        # Polarity 'positive': higher raw value is better.
        # -0.05 > -0.30, so index 0 ranks first.
        # Normalize: -0.05 → 1.0, -0.30 → 0.0
        assert ranked[0][0] == 0
        assert ranked[1][0] == 1


# ── Property 13: Composite Score Is Dot Product ───────────────────────────────


class TestCompositeScore:
    def test_single_metric_score_equals_normalized_times_weight(self) -> None:
        """With one metric, composite = normalized * weight."""
        engine = _engine_with_weights(
            sharpe=1.0, sortino=0.0, max_drawdown=0.0, calmar=0.0, win_rate=0.0, profit_factor=0.0
        )
        metrics = [
            {"sharpe": 1.0},
            {"sharpe": 2.0},
            {"sharpe": 3.0},
        ]
        ranked = engine.rank(metrics)
        # Normalized: [0.0, 0.5, 1.0], weight=1.0
        # Scores: [0.0, 0.5, 1.0]
        # Sorted descending: index 2 (1.0), index 1 (0.5), index 0 (0.0)
        assert ranked[0] == (2, pytest.approx(1.0))
        assert ranked[1] == (1, pytest.approx(0.5))
        assert ranked[2] == (0, pytest.approx(0.0))

    def test_two_metrics_weighted_sum(self) -> None:
        """Composite = sum of (normalized * weight) across active metrics."""
        engine = _engine_with_weights(
            sharpe=0.5, sortino=0.5, max_drawdown=0.0, calmar=0.0, win_rate=0.0, profit_factor=0.0
        )
        metrics = [
            {"sharpe": 1.0, "sortino": 1.0},
            {"sharpe": 3.0, "sortino": 3.0},
        ]
        ranked = engine.rank(metrics)
        # Both metrics: normalized [0, 1] for each, weight 0.5
        # Index 0: 0.0*0.5 + 0.0*0.5 = 0.0
        # Index 1: 1.0*0.5 + 1.0*0.5 = 1.0
        assert ranked[0] == (1, pytest.approx(1.0))
        assert ranked[1] == (0, pytest.approx(0.0))


# ── Property 14: Ranking Is Descending ────────────────────────────────────────


class TestRankingOrder:
    @given(
        n=st.integers(min_value=2, max_value=20),
        seed=st.integers(min_value=0, max_value=10000),
    )
    @settings(max_examples=50)
    def test_property_scores_non_increasing(self, n: int, seed: int) -> None:
        """Output scores are in non-increasing order."""
        rng = np.random.default_rng(seed)
        engine = _default_engine()
        metrics = [
            {
                "sharpe": float(rng.uniform(-1, 3)),
                "sortino": float(rng.uniform(-1, 3)),
                "max_drawdown": float(rng.uniform(-0.5, 0)),
                "calmar": float(rng.uniform(0, 3)),
                "win_rate": float(rng.uniform(0, 1)),
                "profit_factor": float(rng.uniform(0, 5)),
            }
            for _ in range(n)
        ]
        ranked = engine.rank(metrics)
        scores = [score for _, score in ranked]
        for i in range(1, len(scores)):
            assert scores[i - 1] >= scores[i] - 1e-12


# ── Property 15: Zero-Weight Metric Exclusion ─────────────────────────────────


class TestZeroWeightExclusion:
    def test_zero_weight_metric_does_not_affect_scores(self) -> None:
        """Changing a zero-weight metric's values should not change scores."""
        engine = _engine_with_weights(
            sharpe=1.0, sortino=0.0, max_drawdown=0.0, calmar=0.0, win_rate=0.0, profit_factor=0.0
        )
        metrics_a = [
            {"sharpe": 1.0, "sortino": 100.0},
            {"sharpe": 2.0, "sortino": -100.0},
        ]
        metrics_b = [
            {"sharpe": 1.0, "sortino": 0.0},
            {"sharpe": 2.0, "sortino": 0.0},
        ]
        ranked_a = engine.rank(metrics_a)
        ranked_b = engine.rank(metrics_b)
        # Same scores regardless of sortino values
        assert ranked_a[0][0] == ranked_b[0][0]
        assert ranked_a[0][1] == pytest.approx(ranked_b[0][1])


# ── Edge Cases ────────────────────────────────────────────────────────────────


class TestRankingEdgeCases:
    def test_all_nan_metrics_returns_empty(self) -> None:
        engine = _default_engine()
        metrics = [
            {
                "sharpe": float("nan"),
                "sortino": float("nan"),
                "max_drawdown": float("nan"),
                "calmar": float("nan"),
                "win_rate": float("nan"),
                "profit_factor": float("nan"),
            },
        ]
        ranked = engine.rank(metrics)
        assert ranked == []

    def test_single_candidate_valid_score(self) -> None:
        engine = _default_engine()
        metrics = [
            {"sharpe": 2.0, "sortino": 1.5, "max_drawdown": -0.1, "calmar": 3.0, "win_rate": 0.6, "profit_factor": 2.0},
        ]
        ranked = engine.rank(metrics)
        assert len(ranked) == 1
        assert ranked[0][0] == 0
        # Single candidate: all metrics normalize to 0.0 (identical values)
        assert ranked[0][1] == pytest.approx(0.0)

    def test_empty_metrics_list_returns_empty(self) -> None:
        engine = _default_engine()
        assert engine.rank([]) == []


# ── Partial NaN Handling (QA Fix) ─────────────────────────────────────────────


class TestPartialNaNHandling:
    """Candidates with some NaN metrics should still be scored using available metrics."""

    def test_partial_nan_candidate_included(self) -> None:
        """A candidate with NaN in one metric is scored using remaining metrics."""
        engine = _default_engine()
        metrics = [
            {
                "sharpe": 2.0,
                "sortino": 1.5,
                "max_drawdown": -0.1,
                "calmar": float("nan"),
                "win_rate": 0.6,
                "profit_factor": 2.0,
            },
            {"sharpe": 1.0, "sortino": 1.0, "max_drawdown": -0.2, "calmar": 1.0, "win_rate": 0.5, "profit_factor": 1.5},
        ]
        ranked = engine.rank(metrics)
        # Both candidates should be present (partial NaN doesn't exclude)
        assert len(ranked) == 2

    def test_partial_nan_multiple_candidates(self) -> None:
        """Multiple candidates with different NaN patterns all get ranked."""
        engine = _engine_with_weights(
            sharpe=0.5, sortino=0.5, max_drawdown=0.0, calmar=0.0, win_rate=0.0, profit_factor=0.0
        )
        metrics = [
            {"sharpe": 1.0, "sortino": float("nan")},  # Only sharpe available
            {"sharpe": float("nan"), "sortino": 2.0},  # Only sortino available
            {"sharpe": 3.0, "sortino": 3.0},  # Both available
        ]
        ranked = engine.rank(metrics)
        # All three candidates should be included
        assert len(ranked) == 3
        # Candidate 2 (index 2) has best scores in both metrics → highest rank
        assert ranked[0][0] == 2

    def test_all_nan_candidate_still_excluded(self) -> None:
        """A candidate with ALL active metrics as NaN is excluded."""
        engine = _default_engine()
        metrics = [
            {
                "sharpe": float("nan"),
                "sortino": float("nan"),
                "max_drawdown": float("nan"),
                "calmar": float("nan"),
                "win_rate": float("nan"),
                "profit_factor": float("nan"),
            },
            {"sharpe": 1.0, "sortino": 1.0, "max_drawdown": -0.1, "calmar": 1.0, "win_rate": 0.5, "profit_factor": 1.5},
        ]
        ranked = engine.rank(metrics)
        # Only candidate 1 (index 1) should be present
        assert len(ranked) == 1
        assert ranked[0][0] == 1

    def test_nan_calmar_common_scenario(self) -> None:
        """NaN calmar (from zero drawdown) doesn't exclude viable candidate."""
        engine = _engine_with_weights(
            sharpe=0.4, sortino=0.3, max_drawdown=0.2, calmar=0.1, win_rate=0.0, profit_factor=0.0
        )
        metrics = [
            {
                "sharpe": 3.0,
                "sortino": 2.5,
                "max_drawdown": 0.0,
                "calmar": float("nan"),
                "win_rate": 0.8,
                "profit_factor": 3.0,
            },  # Perfect curve → NaN calmar
            {"sharpe": 1.0, "sortino": 1.0, "max_drawdown": -0.2, "calmar": 2.0, "win_rate": 0.5, "profit_factor": 1.5},
        ]
        ranked = engine.rank(metrics)
        assert len(ranked) == 2
        # First candidate (index 0) should rank higher — superior sharpe/sortino/drawdown
        assert ranked[0][0] == 0
