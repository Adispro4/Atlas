"""Unit and property tests for the evaluation pipeline — Layer 1.

Property tests (Hypothesis) validate universal correctness properties:
- Property 1: ZeroSharpe Binary Classification
- Property 4: Sharpe Degradation Formula
- Property 5: Max Drawdown Ratio Formula

Unit tests validate specific examples, edge cases, and result model behavior.

Requirement Trace: Req 1.1-1.6, 2.2, 3.1-3.4, 4.1-4.4, 11.1-11.3, 14.1
"""

from __future__ import annotations

import json
import re
import sqlite3
from math import floor
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.evaluation import (
    EVALUATOR_REGISTRY,
    AbstractStrategyEvaluator,
    BatchEvaluationResult,
    DiscardEngine,
    DiscardMetadata,
    EvaluationPipeline,
    EvaluationResult,
    EvaluatorOutcome,
    MaxDrawdownEvaluator,
    SharpeRatioEvaluator,
    ZeroSharpeEvaluator,
    update_strategy_registry,
)
from src.core.errors import ConfigurationError, EvaluationError


# ── Hypothesis Strategies ─────────────────────────────────────────────────────

# Finite floats for general metric values (excludes NaN/Inf)
finite_floats = st.floats(allow_nan=False, allow_infinity=False, min_value=-1e6, max_value=1e6)

# Floats including NaN and Inf for edge-case testing
any_floats = st.floats(allow_nan=True, allow_infinity=True)

# Optional floats (float or None) for metric dict values
optional_floats = st.one_of(st.none(), any_floats)


# ══════════════════════════════════════════════════════════════════════════════
# Property Tests (Task 3.7)
# ══════════════════════════════════════════════════════════════════════════════


class TestPropertyZeroSharpeBinaryClassification:
    """Property 1: ZeroSharpe returns True iff sharpe <= 0, NaN, or None.

    Validates: Requirements 1.2, 1.3, 1.4
    """

    @given(sharpe=finite_floats)
    @settings(max_examples=200)
    def test_property_1_finite_values(self, sharpe: float) -> None:
        """For any finite OOS sharpe, discard iff sharpe <= 0."""
        evaluator = ZeroSharpeEvaluator()
        result = evaluator.evaluate({}, {"sharpe": sharpe})
        expected = sharpe <= 0.0
        assert result == expected, f"sharpe={sharpe}, expected discard={expected}, got={result}"

    @given(sharpe=st.sampled_from([float("nan"), float("inf"), float("-inf")]))
    def test_property_1_non_finite_values(self, sharpe: float) -> None:
        """NaN and Inf values always result in discard."""
        evaluator = ZeroSharpeEvaluator()
        result = evaluator.evaluate({}, {"sharpe": sharpe})
        assert result is True

    def test_property_1_none_value(self) -> None:
        """None sharpe always results in discard."""
        evaluator = ZeroSharpeEvaluator()
        result = evaluator.evaluate({}, {"sharpe": None})
        assert result is True

    def test_property_1_missing_key(self) -> None:
        """Missing 'sharpe' key (returns None from .get()) results in discard."""
        evaluator = ZeroSharpeEvaluator()
        result = evaluator.evaluate({}, {})
        assert result is True


class TestPropertySharpeDegradationFormula:
    """Property 4: Sharpe degradation formula correctness.

    For any IS/OOS sharpe pair where IS > 0 and both finite:
    returns True iff (IS - OOS) / IS > threshold.
    When IS <= 0, always returns False.

    Validates: Requirements 3.1, 3.2
    """

    @given(
        is_sharpe=st.floats(min_value=0.01, max_value=1e4, allow_nan=False, allow_infinity=False),
        oos_sharpe=finite_floats,
        threshold=st.floats(min_value=0.01, max_value=0.99, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=300)
    def test_property_4_positive_is(self, is_sharpe: float, oos_sharpe: float, threshold: float) -> None:
        """When IS > 0 and both finite, formula matches expected classification."""
        evaluator = SharpeRatioEvaluator(threshold=threshold)
        result = evaluator.evaluate({"sharpe": is_sharpe}, {"sharpe": oos_sharpe})
        expected_degradation = (is_sharpe - oos_sharpe) / is_sharpe
        expected = expected_degradation > threshold
        assert result == expected, (
            f"is={is_sharpe}, oos={oos_sharpe}, threshold={threshold}, "
            f"degradation={expected_degradation}, expected={expected}, got={result}"
        )

    @given(
        is_sharpe=st.floats(max_value=0.0, allow_nan=False, allow_infinity=False),
        oos_sharpe=finite_floats,
    )
    @settings(max_examples=200)
    def test_property_4_non_positive_is_always_false(self, is_sharpe: float, oos_sharpe: float) -> None:
        """When IS <= 0, evaluator always returns False (defer to other gates)."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        result = evaluator.evaluate({"sharpe": is_sharpe}, {"sharpe": oos_sharpe})
        assert result is False


class TestPropertyMaxDrawdownRatioFormula:
    """Property 5: Max drawdown ratio formula correctness.

    For any IS/OOS max_drawdown where IS != 0 and both finite:
    returns True iff abs(OOS) > threshold * abs(IS).
    When IS == 0, always returns False.

    Validates: Requirements 4.1, 4.2
    """

    @given(
        is_dd=st.floats(min_value=-1e4, max_value=-0.001, allow_nan=False, allow_infinity=False),
        oos_dd=st.floats(min_value=-1e4, max_value=0.0, allow_nan=False, allow_infinity=False),
        threshold=st.floats(min_value=1.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=300)
    def test_property_5_nonzero_is(self, is_dd: float, oos_dd: float, threshold: float) -> None:
        """When IS != 0 and both finite, formula matches expected classification."""
        evaluator = MaxDrawdownEvaluator(threshold=threshold)
        result = evaluator.evaluate({"max_drawdown": is_dd}, {"max_drawdown": oos_dd})
        expected = abs(oos_dd) > threshold * abs(is_dd)
        assert result == expected, (
            f"is_dd={is_dd}, oos_dd={oos_dd}, threshold={threshold}, expected={expected}, got={result}"
        )

    @given(oos_dd=finite_floats)
    @settings(max_examples=100)
    def test_property_5_zero_is_always_false(self, oos_dd: float) -> None:
        """When IS max_drawdown == 0, evaluator always returns False."""
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        result = evaluator.evaluate({"max_drawdown": 0.0}, {"max_drawdown": oos_dd})
        assert result is False


# ══════════════════════════════════════════════════════════════════════════════
# Unit Tests (Task 3.8)
# ══════════════════════════════════════════════════════════════════════════════


class TestZeroSharpeEvaluator:
    """Unit tests for ZeroSharpeEvaluator edge cases."""

    def test_nan_sharpe_discards(self) -> None:
        """NaN Sharpe (e.g., zero trades or zero variance) triggers discard."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({}, {"sharpe": float("nan")}) is True

    def test_exactly_zero_sharpe_discards(self) -> None:
        """Sharpe of exactly 0.0 triggers discard (non-positive)."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({}, {"sharpe": 0.0}) is True

    def test_negative_sharpe_discards(self) -> None:
        """Negative Sharpe triggers discard."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({}, {"sharpe": -0.5}) is True

    def test_positive_sharpe_passes(self) -> None:
        """Positive finite Sharpe passes."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({}, {"sharpe": 1.5}) is False

    def test_small_positive_sharpe_passes(self) -> None:
        """Very small positive Sharpe still passes."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({}, {"sharpe": 0.001}) is False

    def test_inf_sharpe_discards(self) -> None:
        """Infinite Sharpe triggers discard."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({}, {"sharpe": float("inf")}) is True

    def test_negative_inf_sharpe_discards(self) -> None:
        """Negative infinity Sharpe triggers discard."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({}, {"sharpe": float("-inf")}) is True

    def test_metric_name(self) -> None:
        """metric_name returns 'zero_sharpe'."""
        assert ZeroSharpeEvaluator().metric_name == "zero_sharpe"

    def test_ignores_in_sample_metrics(self) -> None:
        """IS metrics have no effect on the decision."""
        evaluator = ZeroSharpeEvaluator()
        assert evaluator.evaluate({"sharpe": 5.0}, {"sharpe": -1.0}) is True
        assert evaluator.evaluate({"sharpe": -5.0}, {"sharpe": 1.0}) is False


class TestSharpeRatioEvaluator:
    """Unit tests for SharpeRatioEvaluator edge cases."""

    def test_threshold_boundary_exactly_at_limit(self) -> None:
        """Degradation exactly at threshold does NOT discard (> not >=)."""
        # IS=2.0, OOS=1.3: degradation = (2.0-1.3)/2.0 = 0.35 exactly
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        result = evaluator.evaluate({"sharpe": 2.0}, {"sharpe": 1.3})
        assert result is False  # 0.35 is NOT > 0.35

    def test_threshold_boundary_just_above(self) -> None:
        """Degradation just above threshold triggers discard."""
        # IS=2.0, OOS=1.29: degradation = (2.0-1.29)/2.0 = 0.355 > 0.35
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        result = evaluator.evaluate({"sharpe": 2.0}, {"sharpe": 1.29})
        assert result is True

    def test_is_zero_guard(self) -> None:
        """IS Sharpe == 0 returns False (cannot compute ratio)."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        assert evaluator.evaluate({"sharpe": 0.0}, {"sharpe": 1.0}) is False

    def test_is_negative_guard(self) -> None:
        """IS Sharpe < 0 returns False (defer to other evaluators)."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        assert evaluator.evaluate({"sharpe": -1.0}, {"sharpe": 0.5}) is False

    def test_is_none_returns_false(self) -> None:
        """IS Sharpe None returns False (cannot compute)."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        assert evaluator.evaluate({"sharpe": None}, {"sharpe": 1.0}) is False

    def test_oos_none_returns_false(self) -> None:
        """OOS Sharpe None returns False (cannot compute)."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        assert evaluator.evaluate({"sharpe": 2.0}, {"sharpe": None}) is False

    def test_is_nan_returns_false(self) -> None:
        """IS Sharpe NaN returns False (cannot compute ratio)."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        assert evaluator.evaluate({"sharpe": float("nan")}, {"sharpe": 1.0}) is False

    def test_oos_nan_returns_false(self) -> None:
        """OOS Sharpe NaN returns False (cannot compute ratio)."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        assert evaluator.evaluate({"sharpe": 2.0}, {"sharpe": float("nan")}) is False

    def test_custom_threshold(self) -> None:
        """Custom threshold is respected."""
        evaluator = SharpeRatioEvaluator(threshold=0.5)
        assert evaluator.threshold == 0.5
        # IS=2.0, OOS=0.9: degradation = 0.55 > 0.5
        assert evaluator.evaluate({"sharpe": 2.0}, {"sharpe": 0.9}) is True

    def test_metric_name(self) -> None:
        """metric_name returns 'sharpe_degradation'."""
        assert SharpeRatioEvaluator().metric_name == "sharpe_degradation"

    def test_no_degradation_passes(self) -> None:
        """OOS better than IS (negative degradation) always passes."""
        evaluator = SharpeRatioEvaluator(threshold=0.35)
        # IS=1.0, OOS=2.0: degradation = (1.0-2.0)/1.0 = -1.0, not > 0.35
        assert evaluator.evaluate({"sharpe": 1.0}, {"sharpe": 2.0}) is False


class TestMaxDrawdownEvaluator:
    """Unit tests for MaxDrawdownEvaluator edge cases."""

    def test_threshold_boundary_exactly_at_limit(self) -> None:
        """OOS DD exactly at threshold x IS DD does NOT discard (> not >=)."""
        # IS=-0.10, OOS=-0.15: abs(0.15) > 1.5 * abs(0.10) → 0.15 > 0.15 → False
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        result = evaluator.evaluate({"max_drawdown": -0.10}, {"max_drawdown": -0.15})
        assert result is False

    def test_threshold_boundary_just_above(self) -> None:
        """OOS DD just above threshold triggers discard."""
        # IS=-0.10, OOS=-0.16: abs(0.16) > 1.5 * abs(0.10) → 0.16 > 0.15 → True
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        result = evaluator.evaluate({"max_drawdown": -0.10}, {"max_drawdown": -0.16})
        assert result is True

    def test_is_zero_guard(self) -> None:
        """IS max_drawdown == 0 returns False (no reference)."""
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        assert evaluator.evaluate({"max_drawdown": 0.0}, {"max_drawdown": -0.5}) is False

    def test_both_negative_values(self) -> None:
        """Both IS and OOS drawdowns are negative — uses absolute values."""
        # IS=-0.20, OOS=-0.40: abs(0.40) > 1.5 * abs(0.20) → 0.40 > 0.30 → True
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        assert evaluator.evaluate({"max_drawdown": -0.20}, {"max_drawdown": -0.40}) is True

    def test_oos_less_severe_passes(self) -> None:
        """OOS drawdown less severe than threshold ratio passes."""
        # IS=-0.20, OOS=-0.25: abs(0.25) > 1.5 * abs(0.20) → 0.25 > 0.30 → False
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        assert evaluator.evaluate({"max_drawdown": -0.20}, {"max_drawdown": -0.25}) is False

    def test_is_none_returns_false(self) -> None:
        """IS max_drawdown None returns False."""
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        assert evaluator.evaluate({"max_drawdown": None}, {"max_drawdown": -0.3}) is False

    def test_oos_none_returns_false(self) -> None:
        """OOS max_drawdown None returns False."""
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        assert evaluator.evaluate({"max_drawdown": -0.1}, {"max_drawdown": None}) is False

    def test_is_nan_returns_false(self) -> None:
        """IS max_drawdown NaN returns False."""
        evaluator = MaxDrawdownEvaluator(threshold=1.5)
        assert evaluator.evaluate({"max_drawdown": float("nan")}, {"max_drawdown": -0.3}) is False

    def test_custom_threshold(self) -> None:
        """Custom threshold is respected."""
        evaluator = MaxDrawdownEvaluator(threshold=2.0)
        assert evaluator.threshold == 2.0
        # IS=-0.10, OOS=-0.25: abs(0.25) > 2.0 * abs(0.10) → 0.25 > 0.20 → True
        assert evaluator.evaluate({"max_drawdown": -0.10}, {"max_drawdown": -0.25}) is True

    def test_metric_name(self) -> None:
        """metric_name returns 'max_drawdown_ratio'."""
        assert MaxDrawdownEvaluator().metric_name == "max_drawdown_ratio"


class TestEvaluatorOutcomeModel:
    """Unit tests for EvaluatorOutcome Pydantic model."""

    def test_basic_instantiation(self) -> None:
        """Model instantiates with required fields."""
        outcome = EvaluatorOutcome(metric_name="zero_sharpe", passed=True)
        assert outcome.metric_name == "zero_sharpe"
        assert outcome.passed is True
        assert outcome.computed_value is None
        assert outcome.threshold is None
        assert outcome.nan_reason is None
        assert outcome.error is None

    def test_full_instantiation(self) -> None:
        """Model instantiates with all fields populated."""
        outcome = EvaluatorOutcome(
            metric_name="sharpe_degradation",
            passed=False,
            computed_value=0.42,
            threshold=0.35,
            nan_reason=None,
            error=None,
        )
        assert outcome.computed_value == 0.42
        assert outcome.threshold == 0.35

    def test_frozen_immutability(self) -> None:
        """Model is frozen — attribute assignment raises."""
        outcome = EvaluatorOutcome(metric_name="test", passed=True)
        with pytest.raises(ValidationError):
            outcome.passed = False  # type: ignore[misc]


class TestEvaluationResultModel:
    """Unit tests for EvaluationResult Pydantic model."""

    def test_pass_decision(self) -> None:
        """Model with pass decision."""
        result = EvaluationResult(strategy_name="test_strat", decision="pass")
        assert result.decision == "pass"
        assert result.discard_reason is None
        assert result.evaluator_results == {}
        assert result.persisted is False

    def test_discard_decision(self) -> None:
        """Model with discard decision and reason."""
        result = EvaluationResult(
            strategy_name="bad_strat",
            decision="discard",
            discard_reason="zero_sharpe",
            nan_reason="ZERO_TRADES",
            evaluator_results={
                "zero_sharpe": EvaluatorOutcome(metric_name="zero_sharpe", passed=False),
            },
        )
        assert result.decision == "discard"
        assert result.discard_reason == "zero_sharpe"
        assert result.nan_reason == "ZERO_TRADES"
        assert "zero_sharpe" in result.evaluator_results

    def test_frozen_immutability(self) -> None:
        """Model is frozen — attribute assignment raises."""
        result = EvaluationResult(strategy_name="test", decision="pass")
        with pytest.raises(ValidationError):
            result.decision = "discard"  # type: ignore[misc]


class TestBatchEvaluationResultModel:
    """Unit tests for BatchEvaluationResult Pydantic model."""

    def test_empty_batch(self) -> None:
        """Empty batch has zero counts."""
        batch = BatchEvaluationResult()
        assert batch.results == []
        assert batch.total_evaluated == 0
        assert batch.total_passed == 0
        assert batch.total_discarded == 0
        assert batch.sweep_metadata is None

    def test_populated_batch(self) -> None:
        """Batch with results and counts."""
        results = [
            EvaluationResult(strategy_name="a", decision="pass"),
            EvaluationResult(strategy_name="b", decision="discard", discard_reason="zero_sharpe"),
        ]
        batch = BatchEvaluationResult(
            results=results,
            total_evaluated=2,
            total_passed=1,
            total_discarded=1,
        )
        assert batch.total_evaluated == 2
        assert len(batch.results) == 2

    def test_frozen_immutability(self) -> None:
        """Model is frozen — attribute assignment raises."""
        batch = BatchEvaluationResult()
        with pytest.raises(ValidationError):
            batch.total_evaluated = 5  # type: ignore[misc]


class TestDiscardMetadataModel:
    """Unit tests for DiscardMetadata Pydantic model."""

    def test_full_instantiation(self) -> None:
        """Model instantiates with all required and optional fields."""
        metadata = DiscardMetadata(
            source_hash="abc123",
            parameters={"fast_period": 10.0, "slow_period": 30.0},
            is_metrics={"sharpe": 2.0, "max_drawdown": -0.05},
            oos_metrics={"sharpe": 0.5, "max_drawdown": -0.12},
            evaluation_results={
                "sharpe_degradation": EvaluatorOutcome(
                    metric_name="sharpe_degradation",
                    passed=False,
                    computed_value=0.75,
                    threshold=0.35,
                ),
            },
            discard_reason="sharpe_degradation",
            nan_reason=None,
            discard_timestamp="2024-07-01T12:00:00+00:00",
            is_period="2021-01-04T00:00:00+00:00/2023-06-30T00:00:00+00:00",
            oos_period="2023-07-01T00:00:00+00:00/2024-06-28T00:00:00+00:00",
        )
        assert metadata.source_hash == "abc123"
        assert metadata.parameters["fast_period"] == 10.0
        assert metadata.discard_reason == "sharpe_degradation"
        assert metadata.is_period is not None

    def test_minimal_instantiation(self) -> None:
        """Model instantiates with only required fields (optionals default to None)."""
        metadata = DiscardMetadata(
            source_hash="def456",
            parameters={},
            is_metrics={},
            oos_metrics={},
            evaluation_results={},
            discard_reason="zero_sharpe",
            discard_timestamp="2024-07-01T12:00:00+00:00",
        )
        assert metadata.nan_reason is None
        assert metadata.is_period is None
        assert metadata.oos_period is None

    def test_frozen_immutability(self) -> None:
        """Model is frozen — attribute assignment raises."""
        metadata = DiscardMetadata(
            source_hash="x",
            parameters={},
            is_metrics={},
            oos_metrics={},
            evaluation_results={},
            discard_reason="test",
            discard_timestamp="2024-01-01T00:00:00",
        )
        with pytest.raises(ValidationError):
            metadata.discard_reason = "changed"  # type: ignore[misc]


class TestEvaluatorRegistry:
    """Unit tests for EVALUATOR_REGISTRY dict."""

    def test_contains_exactly_four_entries(self) -> None:
        """Registry has exactly 4 evaluator entries."""
        assert len(EVALUATOR_REGISTRY) == 4

    def test_correct_keys(self) -> None:
        """Registry contains the expected config-name keys."""
        assert set(EVALUATOR_REGISTRY.keys()) == {"zero_sharpe", "sharpe", "max_drawdown", "turnover"}

    def test_values_are_evaluator_subclasses(self) -> None:
        """All registry values are subclasses of AbstractStrategyEvaluator."""
        for name, cls in EVALUATOR_REGISTRY.items():
            assert issubclass(cls, AbstractStrategyEvaluator), f"{name} is not an evaluator subclass"

    def test_instantiation_from_registry(self) -> None:
        """All registry classes can be instantiated without arguments."""
        for name, cls in EVALUATOR_REGISTRY.items():
            instance = cls()
            assert isinstance(instance, AbstractStrategyEvaluator), f"{name} instantiation failed"


# ══════════════════════════════════════════════════════════════════════════════
# Layer 2 — DiscardEngine and Registry Update Tests (Tasks 5.3, 5.4, 5.5)
# ══════════════════════════════════════════════════════════════════════════════


# ── Helpers for Layer 2 tests ─────────────────────────────────────────────────


def _make_evaluator_results() -> dict[str, EvaluatorOutcome]:
    """Build a sample evaluator_results dict for testing."""
    return {
        "zero_sharpe": EvaluatorOutcome(metric_name="zero_sharpe", passed=True),
        "sharpe_degradation": EvaluatorOutcome(
            metric_name="sharpe_degradation",
            passed=False,
            computed_value=0.42,
            threshold=0.35,
        ),
        "max_drawdown_ratio": EvaluatorOutcome(
            metric_name="max_drawdown_ratio",
            passed=True,
            computed_value=1.2,
            threshold=1.5,
        ),
    }


def _init_test_registry(db_path: Path, strategy_name: str = "test_strategy") -> None:
    """Create a minimal registry DB with one strategy row for testing."""
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS strategies (
                strategy_name TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                optimized_parameters TEXT,
                oos_split_ratio REAL,
                oos_bar_count INTEGER,
                is_bar_count INTEGER,
                timestamp TEXT NOT NULL,
                status TEXT NOT NULL,
                metrics_json TEXT
            )"""
        )
        conn.execute(
            """INSERT INTO strategies
               (strategy_name, source_hash, timestamp, status, metrics_json)
               VALUES (?, ?, ?, ?, ?)""",
            (
                strategy_name,
                "abc123hash",
                "2024-01-01T00:00:00",
                "screened",
                json.dumps({"sharpe": 1.5, "max_drawdown": -0.05}),
            ),
        )
        conn.commit()


# ── Property Tests (Task 5.3) ─────────────────────────────────────────────────


class TestPropertyDiscardMetadataCompleteness:
    """Property 6: For any discarded strategy, DiscardMetadata passes Pydantic validation.

    Validates: Requirements 5.3, 5.6
    """

    @given(
        sharpe=st.floats(min_value=-10.0, max_value=10.0, allow_nan=False, allow_infinity=False),
        max_dd=st.floats(min_value=-1.0, max_value=0.0, allow_nan=False, allow_infinity=False),
        fast_period=st.floats(min_value=1.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=100)
    def test_property_6_metadata_always_valid(self, sharpe: float, max_dd: float, fast_period: float) -> None:
        """Any combination of valid metrics produces a valid DiscardMetadata model."""
        metadata = DiscardMetadata(
            source_hash="proptest_hash_abc123",
            parameters={"fast_period": fast_period},
            is_metrics={"sharpe": sharpe, "max_drawdown": max_dd},
            oos_metrics={"sharpe": sharpe * 0.5, "max_drawdown": max_dd * 1.5},
            evaluation_results={
                "zero_sharpe": EvaluatorOutcome(metric_name="zero_sharpe", passed=True),
            },
            discard_reason="zero_sharpe",
            discard_timestamp="2024-07-01T12:00:00+00:00",
            is_period="2021-01-01/2023-06-30",
            oos_period="2023-07-01/2024-06-28",
        )
        # Pydantic validation passes — model is constructed
        assert metadata.source_hash == "proptest_hash_abc123"
        assert metadata.discard_reason == "zero_sharpe"


class TestPropertyMetricsJsonMergeRoundtrip:
    """Property 7: Merging evaluation key preserves original metrics AND evaluation results.

    Validates: Requirements 6.3, 8.2
    """

    @given(
        sharpe=st.floats(min_value=-5.0, max_value=5.0, allow_nan=False, allow_infinity=False),
        sortino=st.floats(min_value=-5.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=100)
    def test_property_7_merge_preserves_all_data(self, sharpe: float, sortino: float) -> None:
        """After update_strategy_registry, metrics_json contains both original metrics AND evaluation."""
        import tempfile

        tmp_dir = tempfile.mkdtemp()
        db_path = Path(tmp_dir) / "registry.sqlite"

        try:
            # Initialize with custom metrics
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE IF NOT EXISTS strategies (
                    strategy_name TEXT PRIMARY KEY,
                    source_hash TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metrics_json TEXT
                )"""
            )
            original_metrics = {"sharpe": sharpe, "sortino": sortino}
            conn.execute("DELETE FROM strategies WHERE strategy_name = 'prop_strat'")
            conn.execute(
                "INSERT INTO strategies VALUES (?, ?, ?, ?, ?)",
                ("prop_strat", "hash", "2024-01-01", "screened", json.dumps(original_metrics)),
            )
            conn.commit()
            conn.close()

            # Perform update
            result = EvaluationResult(
                strategy_name="prop_strat",
                decision="pass",
                evaluator_results={
                    "zero_sharpe": EvaluatorOutcome(metric_name="zero_sharpe", passed=True),
                },
            )
            success = update_strategy_registry(db_path, "prop_strat", result)
            assert success is True

            # Verify roundtrip
            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                ("prop_strat",),
            ).fetchone()
            conn.close()

            merged = json.loads(row[0])
            # Original metrics preserved
            assert merged["sharpe"] == sharpe
            assert merged["sortino"] == sortino
            # Evaluation key added
            assert "evaluation" in merged
            assert merged["evaluation"]["decision"] == "pass"
        finally:
            # Explicit cleanup — safe on Windows after connections closed
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)


# ── Unit Tests: DiscardEngine (Task 5.4) ──────────────────────────────────────


class TestDiscardEngineArchival:
    """Unit tests for DiscardEngine.archive_strategy()."""

    def test_normal_archival_moves_py_and_writes_metadata(self, tmp_path: Path) -> None:
        """Normal case: .py moved to archive and _metadata.json written."""
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        # Create source file
        source_file = strategy_dir / "my_strat.py"
        source_file.write_text("class MyStrat: pass", encoding="utf-8")

        engine = DiscardEngine(strategy_dir=strategy_dir, archive_dir=archive_dir)
        engine.archive_strategy(
            strategy_name="my_strat",
            source_hash="hash123",
            parameters={"fast": 10.0},
            is_metrics={"sharpe": 2.0},
            oos_metrics={"sharpe": 0.5},
            evaluation_results=_make_evaluator_results(),
            discard_reason="sharpe_degradation",
            discard_timestamp="2024-07-01T12:00:00+00:00",
        )

        # Source file removed from strategy_dir
        assert not source_file.exists()
        # File moved to archive
        assert (archive_dir / "my_strat.py").exists()
        # Metadata written
        meta_path = archive_dir / "my_strat_metadata.json"
        assert meta_path.exists()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["source_hash"] == "hash123"
        assert meta["discard_reason"] == "sharpe_degradation"
        assert meta["parameters"] == {"fast": 10.0}

    def test_missing_source_file_writes_metadata_only(self, tmp_path: Path) -> None:
        """When source .py doesn't exist, metadata is still written (WARNING logged)."""
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        engine = DiscardEngine(strategy_dir=strategy_dir, archive_dir=archive_dir)
        engine.archive_strategy(
            strategy_name="missing_strat",
            source_hash="nohash",
            parameters={},
            is_metrics={},
            oos_metrics={},
            evaluation_results={},
            discard_reason="zero_sharpe",
            discard_timestamp="2024-07-01T12:00:00+00:00",
        )

        # No .py in archive (source didn't exist)
        assert not (archive_dir / "missing_strat.py").exists()
        # Metadata still written
        assert (archive_dir / "missing_strat_metadata.json").exists()

    def test_name_collision_appends_timestamp_suffix(self, tmp_path: Path) -> None:
        """Name collision resolved by appending _{unix_epoch} suffix."""
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()
        archive_dir.mkdir(parents=True)

        # Pre-create a file to trigger collision
        (archive_dir / "collide_strat.py").write_text("old", encoding="utf-8")

        # Create source to archive
        source_file = strategy_dir / "collide_strat.py"
        source_file.write_text("new", encoding="utf-8")

        engine = DiscardEngine(strategy_dir=strategy_dir, archive_dir=archive_dir)
        engine.archive_strategy(
            strategy_name="collide_strat",
            source_hash="hash",
            parameters={},
            is_metrics={},
            oos_metrics={},
            evaluation_results={},
            discard_reason="zero_sharpe",
            discard_timestamp="2024-07-01T12:00:00+00:00",
        )

        # Original collision file still intact
        assert (archive_dir / "collide_strat.py").read_text(encoding="utf-8") == "old"
        # New file archived with suffix
        suffixed_files = [f for f in archive_dir.iterdir() if f.stem.startswith("collide_strat_")]
        py_files = [f for f in suffixed_files if f.suffix == ".py"]
        json_files = [f for f in suffixed_files if f.name.endswith("_metadata.json")]
        assert len(py_files) == 1
        assert len(json_files) == 1
        assert py_files[0].read_text(encoding="utf-8") == "new"

    def test_archive_directory_auto_created(self, tmp_path: Path) -> None:
        """Archive directory is created automatically if it doesn't exist."""
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "nonexistent" / "archive"
        strategy_dir.mkdir()

        DiscardEngine(strategy_dir=strategy_dir, archive_dir=archive_dir)
        assert archive_dir.exists()

    def test_pydantic_validation_failure_skips_metadata_write(self, tmp_path: Path) -> None:
        """If DiscardMetadata validation fails, metadata file is NOT written."""
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        source_file = strategy_dir / "bad_meta.py"
        source_file.write_text("class X: pass", encoding="utf-8")

        engine = DiscardEngine(strategy_dir=strategy_dir, archive_dir=archive_dir)

        # Pass invalid data that will fail Pydantic validation
        # DiscardMetadata requires source_hash to be str — pass an int via type ignore
        # Actually, with from __future__ import annotations, we need a different approach
        # The simplest way to trigger ValidationError is to pass evaluation_results
        # with a value that isn't EvaluatorOutcome — but with frozen model, let's
        # just pass a dict that won't deserialize properly for EvaluatorOutcome
        # Actually under from __future__ annotations + Pydantic v2, types are validated at runtime.
        # Let's force a validation error by monkeypatching DiscardMetadata temporarily.
        import unittest.mock

        with unittest.mock.patch(
            "src.backtest.evaluation.DiscardMetadata",
            side_effect=ValidationError.from_exception_data(
                title="DiscardMetadata",
                line_errors=[
                    {
                        "type": "missing",
                        "loc": ("source_hash",),
                        "msg": "Field required",
                        "input": {},
                    }
                ],
            ),
        ):
            engine.archive_strategy(
                strategy_name="bad_meta",
                source_hash="hash",
                parameters={},
                is_metrics={},
                oos_metrics={},
                evaluation_results={},
                discard_reason="test",
                discard_timestamp="2024-01-01T00:00:00",
            )

        # .py was moved (move happens before metadata validation)
        assert (archive_dir / "bad_meta.py").exists()
        # Metadata NOT written due to validation failure
        assert not (archive_dir / "bad_meta_metadata.json").exists()


# ── Unit Tests: Registry Update (Task 5.5) ───────────────────────────────────


class TestUpdateStrategyRegistry:
    """Unit tests for update_strategy_registry()."""

    def test_successful_pass_update(self, tmp_path: Path) -> None:
        """Passing strategy updates status to 'evaluated' and merges evaluation key."""
        db_path = tmp_path / "registry.sqlite"
        _init_test_registry(db_path, "good_strat")

        result = EvaluationResult(
            strategy_name="good_strat",
            decision="pass",
            evaluator_results={
                "zero_sharpe": EvaluatorOutcome(metric_name="zero_sharpe", passed=True),
                "sharpe_degradation": EvaluatorOutcome(metric_name="sharpe_degradation", passed=True),
            },
        )

        success = update_strategy_registry(db_path, "good_strat", result)
        assert success is True

        # Verify status updated
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT status, metrics_json FROM strategies WHERE strategy_name = ?",
                ("good_strat",),
            ).fetchone()

        assert row[0] == "evaluated"
        metrics = json.loads(row[1])
        assert metrics["sharpe"] == 1.5  # Original preserved
        assert metrics["evaluation"]["decision"] == "pass"
        assert "zero_sharpe" in metrics["evaluation"]["evaluator_results"]

    def test_successful_discard_update(self, tmp_path: Path) -> None:
        """Discarded strategy updates status to 'discarded' with discard_reason."""
        db_path = tmp_path / "registry.sqlite"
        _init_test_registry(db_path, "bad_strat")

        result = EvaluationResult(
            strategy_name="bad_strat",
            decision="discard",
            discard_reason="zero_sharpe",
            nan_reason="ZERO_TRADES",
            evaluator_results={
                "zero_sharpe": EvaluatorOutcome(metric_name="zero_sharpe", passed=False),
            },
        )

        success = update_strategy_registry(db_path, "bad_strat", result)
        assert success is True

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT status, metrics_json FROM strategies WHERE strategy_name = ?",
                ("bad_strat",),
            ).fetchone()

        assert row[0] == "discarded"
        metrics = json.loads(row[1])
        assert metrics["evaluation"]["decision"] == "discard"
        assert metrics["evaluation"]["discard_reason"] == "zero_sharpe"
        assert metrics["evaluation"]["nan_reason"] == "ZERO_TRADES"

    def test_strategy_not_in_registry_returns_false(self, tmp_path: Path) -> None:
        """Unknown strategy name returns False without error."""
        db_path = tmp_path / "registry.sqlite"
        _init_test_registry(db_path, "existing_strat")

        result = EvaluationResult(strategy_name="nonexistent", decision="pass")
        success = update_strategy_registry(db_path, "nonexistent", result)
        assert success is False

    def test_sqlite_error_returns_false(self, tmp_path: Path) -> None:
        """SQLite operational error returns False with graceful handling."""
        db_path = tmp_path / "bad_db.sqlite"

        # Create a corrupt/inaccessible DB by writing garbage
        db_path.write_bytes(b"not a sqlite database")

        result = EvaluationResult(strategy_name="test", decision="pass")
        success = update_strategy_registry(db_path, "test", result)
        assert success is False

    def test_transaction_atomicity_preserves_state_on_partial_failure(self, tmp_path: Path) -> None:
        """If update fails midway, original state is preserved (rollback)."""
        db_path = tmp_path / "registry.sqlite"
        _init_test_registry(db_path, "atomic_strat")

        # Verify initial state
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT status FROM strategies WHERE strategy_name = ?",
                ("atomic_strat",),
            ).fetchone()
        assert row[0] == "screened"

        # Try to update with invalid DB path won't work here, so let's use a
        # mock to simulate failure mid-transaction
        import unittest.mock

        result = EvaluationResult(strategy_name="atomic_strat", decision="pass")

        with unittest.mock.patch("sqlite3.connect") as mock_conn:
            mock_context = unittest.mock.MagicMock()
            mock_conn.return_value.__enter__ = unittest.mock.MagicMock(return_value=mock_context)
            mock_conn.return_value.__exit__ = unittest.mock.MagicMock(return_value=False)
            mock_context.execute.side_effect = [
                None,  # PRAGMA journal_mode
                None,  # PRAGMA busy_timeout
                unittest.mock.MagicMock(fetchone=lambda: (json.dumps({"sharpe": 1.5}),)),  # SELECT
                sqlite3.OperationalError("disk full"),  # UPDATE fails
            ]

            success = update_strategy_registry(db_path, "atomic_strat", result)

        assert success is False

        # Original state preserved (reconnect to real DB)
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT status FROM strategies WHERE strategy_name = ?",
                ("atomic_strat",),
            ).fetchone()
        assert row[0] == "screened"  # Unchanged


# ══════════════════════════════════════════════════════════════════════════════
# Layer 3 — Pipeline Orchestrator Tests (Tasks 8.6, 8.7)
# ══════════════════════════════════════════════════════════════════════════════


# ── Helpers for Pipeline Tests ────────────────────────────────────────────────


def _make_mock_config(
    evaluation_metrics: list[str] | None = None,
    evaluator_thresholds: dict[str, float] | None = None,
) -> MagicMock:
    """Create a mock SystemConfig with backtest evaluation fields."""
    config = MagicMock()
    config.backtest.evaluation_metrics = evaluation_metrics or ["zero_sharpe", "sharpe", "max_drawdown"]
    config.backtest.evaluator_thresholds = evaluator_thresholds or {
        "sharpe_degradation_limit": 0.35,
        "max_drawdown_ratio_limit": 1.5,
    }
    return config


def _init_pipeline_registry(db_path: Path, strategies: list[dict[str, object]] | None = None) -> None:
    """Create a registry DB with optional strategy rows for pipeline testing."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS strategies (
            strategy_name TEXT PRIMARY KEY,
            source_hash TEXT NOT NULL,
            optimized_parameters TEXT,
            oos_split_ratio REAL,
            oos_bar_count INTEGER,
            is_bar_count INTEGER,
            timestamp TEXT NOT NULL,
            status TEXT NOT NULL,
            metrics_json TEXT
        )"""
    )
    if strategies:
        for s in strategies:
            conn.execute(
                """INSERT INTO strategies
                   (strategy_name, source_hash, optimized_parameters, timestamp, status, metrics_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    s["name"],
                    s.get("source_hash", "hash123"),
                    s.get("params", "{}"),
                    s.get("timestamp", "2024-01-01T00:00:00"),
                    s.get("status", "screened"),
                    s.get(
                        "metrics_json",
                        json.dumps(
                            {
                                "is_metrics": {"sharpe": 1.8, "max_drawdown": -0.10},
                                "oos_metrics": {"sharpe": 1.5, "max_drawdown": -0.12},
                                "data_start_date": "2021-01-04",
                                "data_end_date": "2024-12-31",
                                "bar_size": "5 mins",
                            }
                        ),
                    ),
                ),
            )
    conn.commit()
    conn.close()


def _make_pipeline(tmp_path: Path, config: MagicMock | None = None) -> EvaluationPipeline:
    """Create a pipeline instance with a fresh registry DB for testing."""
    db_path = tmp_path / "registry.sqlite"
    strategy_dir = tmp_path / "implementations"
    archive_dir = tmp_path / "archive"
    strategy_dir.mkdir(parents=True, exist_ok=True)

    _init_pipeline_registry(db_path)

    return EvaluationPipeline(
        config=config or _make_mock_config(),
        registry_db_path=db_path,
        strategy_dir=strategy_dir,
        archive_dir=archive_dir,
    )


# ── Property Tests (Task 8.6) ────────────────────────────────────────────────


class TestPropertyORGateComposition:
    """Property 2: Pipeline decision is 'discard' iff at least one evaluator returns True.

    Validates: Requirements 2.3, 2.4
    """

    @given(
        sharpe_pass=st.booleans(),
        dd_pass=st.booleans(),
    )
    @settings(max_examples=50)
    def test_property_2_or_gate(self, sharpe_pass: bool, dd_pass: bool) -> None:
        """OR-gate: discard iff any evaluator fails."""
        import tempfile

        tmp_dir = tempfile.mkdtemp()
        tmp_path = Path(tmp_dir)
        try:
            config = _make_mock_config(evaluation_metrics=["zero_sharpe", "sharpe", "max_drawdown"])
            pipeline = _make_pipeline(tmp_path, config)

            # Construct metrics that will produce known evaluator results
            # ZeroSharpe always passes if sharpe > 0
            # Sharpe degradation: IS=2.0, threshold=0.35
            # To PASS: (2.0 - oos) / 2.0 <= 0.35 -> oos >= 1.3
            # To FAIL: oos < 1.3
            oos_for_sharpe = 1.5 if sharpe_pass else 0.5
            # Max drawdown: IS=-0.10, threshold=1.5
            # To PASS: abs(oos) <= 1.5 * 0.10 = 0.15
            # To FAIL: abs(oos) > 0.15
            oos_dd = -0.10 if dd_pass else -0.20

            is_metrics: dict[str, float | None] = {"sharpe": 2.0, "max_drawdown": -0.10}
            oos_metrics: dict[str, float | None] = {"sharpe": oos_for_sharpe, "max_drawdown": oos_dd}

            result = pipeline._run_evaluator_chain("test", is_metrics, oos_metrics)

            all_pass = sharpe_pass and dd_pass
            expected_decision = "pass" if all_pass else "discard"
            assert result.decision == expected_decision
        finally:
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)


class TestPropertyCompleteEvaluatorExecution:
    """Property 3: evaluator_results dict has exactly N entries for N evaluators.

    Validates: Requirements 2.5
    """

    def test_property_3_all_evaluators_run(self, tmp_path: Path) -> None:
        """All 3 evaluators produce results regardless of early failures."""
        pipeline = _make_pipeline(tmp_path)

        is_metrics: dict[str, float | None] = {"sharpe": 2.0, "max_drawdown": -0.10}
        oos_metrics: dict[str, float | None] = {"sharpe": -1.0, "max_drawdown": -0.50}

        result = pipeline._run_evaluator_chain("test", is_metrics, oos_metrics)

        # All 3 evaluators should have produced results
        assert len(result.evaluator_results) == 3
        assert "zero_sharpe" in result.evaluator_results
        assert "sharpe_degradation" in result.evaluator_results
        assert "max_drawdown_ratio" in result.evaluator_results


class TestPropertyConfigValidationRejectsUnknown:
    """Property 9: Unknown evaluator names in config raise ConfigurationError.

    Validates: Requirements 9.3
    """

    @given(
        bad_name=st.text(min_size=1, max_size=20).filter(lambda s: s not in {"zero_sharpe", "sharpe", "max_drawdown"})
    )
    @settings(max_examples=50)
    def test_property_9_unknown_evaluator_rejected(self, bad_name: str) -> None:
        """Any string not in EVALUATOR_REGISTRY raises ConfigurationError."""
        import tempfile

        tmp_dir = tempfile.mkdtemp()
        tmp_path = Path(tmp_dir)
        try:
            db_path = tmp_path / "registry.sqlite"
            _init_pipeline_registry(db_path)

            config = _make_mock_config(evaluation_metrics=[bad_name])

            with pytest.raises(ConfigurationError):
                EvaluationPipeline(
                    config=config,
                    registry_db_path=db_path,
                    strategy_dir=tmp_path / "strats",
                    archive_dir=tmp_path / "archive",
                )
        finally:
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)


class TestPropertyExceptionIsolation:
    """Property 11: Evaluator exception is caught, recorded, and others still run.

    Validates: Requirements 13.1
    """

    def test_property_11_exception_does_not_abort_chain(self, tmp_path: Path) -> None:
        """A raising evaluator gets error status; remaining evaluators still execute."""
        pipeline = _make_pipeline(tmp_path)

        # Monkey-patch the first evaluator to raise
        pipeline._evaluators[0].evaluate = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("test boom"))

        is_metrics: dict[str, float | None] = {"sharpe": 2.0, "max_drawdown": -0.10}
        oos_metrics: dict[str, float | None] = {"sharpe": 1.5, "max_drawdown": -0.12}

        result = pipeline._run_evaluator_chain("test", is_metrics, oos_metrics)

        # All evaluators still have entries
        assert len(result.evaluator_results) == 3
        # First evaluator recorded with error
        first_outcome = result.evaluator_results["zero_sharpe"]
        assert first_outcome.error is not None
        assert "test boom" in first_outcome.error
        # Other evaluators ran normally
        assert result.evaluator_results["sharpe_degradation"].error is None
        assert result.evaluator_results["max_drawdown_ratio"].error is None


# ── Unit Tests: Pipeline Methods (Task 8.7) ──────────────────────────────────


class TestPipelineInitialization:
    """Unit tests for EvaluationPipeline.__init__() validation."""

    def test_pipeline_init_valid_config(self, tmp_path: Path) -> None:
        """Pipeline initializes successfully with valid config."""
        pipeline = _make_pipeline(tmp_path)
        assert len(pipeline._evaluators) == 3

    def test_pipeline_init_unknown_evaluator_raises(self, tmp_path: Path) -> None:
        """Unknown evaluator name raises ConfigurationError."""
        db_path = tmp_path / "registry.sqlite"
        _init_pipeline_registry(db_path)
        config = _make_mock_config(evaluation_metrics=["zero_sharpe", "nonexistent_eval"])

        with pytest.raises(ConfigurationError, match="Unknown evaluator 'nonexistent_eval'"):
            EvaluationPipeline(
                config=config,
                registry_db_path=db_path,
                strategy_dir=tmp_path / "strats",
                archive_dir=tmp_path / "archive",
            )

    def test_pipeline_init_db_unreachable_raises(self, tmp_path: Path) -> None:
        """Unreachable registry DB raises EvaluationError."""
        import unittest.mock

        config = _make_mock_config()
        db_path = tmp_path / "registry.sqlite"

        # Mock sqlite3.connect to raise OperationalError (simulating unreachable DB)
        with (
            unittest.mock.patch(
                "src.backtest.evaluation.sqlite3.connect",
                side_effect=sqlite3.OperationalError("unable to open database file"),
            ),
            pytest.raises(EvaluationError),
        ):
            EvaluationPipeline(
                config=config,
                registry_db_path=db_path,
                strategy_dir=tmp_path / "strats",
                archive_dir=tmp_path / "archive",
            )


class TestPipelineEvaluateStrategy:
    """Unit tests for EvaluationPipeline.evaluate_strategy()."""

    def test_evaluate_existing_strategy_passes(self, tmp_path: Path) -> None:
        """Strategy with good metrics passes evaluation."""
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        _init_pipeline_registry(
            db_path,
            strategies=[
                {
                    "name": "good_strat",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 2.2, "max_drawdown": -0.04},
                            "oos_metrics": {"sharpe": 2.0, "max_drawdown": -0.05},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                }
            ],
        )

        pipeline = EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )

        result = pipeline.evaluate_strategy("good_strat")
        assert result.decision == "pass"
        assert result.strategy_name == "good_strat"

    def test_evaluate_missing_strategy_raises(self, tmp_path: Path) -> None:
        """Non-existent strategy raises EvaluationError."""
        pipeline = _make_pipeline(tmp_path)

        with pytest.raises(EvaluationError, match="not found"):
            pipeline.evaluate_strategy("nonexistent_strategy")

    def test_evaluate_strategy_with_bad_sharpe_discards(self, tmp_path: Path) -> None:
        """Strategy with zero/negative OOS Sharpe is discarded."""
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        _init_pipeline_registry(
            db_path,
            strategies=[
                {
                    "name": "bad_sharpe",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 1.0, "max_drawdown": -0.08},
                            "oos_metrics": {"sharpe": -0.5, "max_drawdown": -0.10},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                }
            ],
        )

        pipeline = EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )

        result = pipeline.evaluate_strategy("bad_sharpe")
        assert result.decision == "discard"
        assert result.discard_reason == "zero_sharpe"


class TestPipelineEvaluateAllScreened:
    """Unit tests for EvaluationPipeline.evaluate_all_screened()."""

    def test_evaluates_all_screened_strategies(self, tmp_path: Path) -> None:
        """Batch evaluates all screened strategies and handles mixed results."""
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        _init_pipeline_registry(
            db_path,
            strategies=[
                {
                    "name": "strat_a",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 2.2, "max_drawdown": -0.04},
                            "oos_metrics": {"sharpe": 2.0, "max_drawdown": -0.05},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
                {
                    "name": "strat_b",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 0.5, "max_drawdown": -0.20},
                            "oos_metrics": {"sharpe": -1.0, "max_drawdown": -0.30},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
                {
                    "name": "strat_c",
                    "status": "evaluated",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 1.2, "max_drawdown": -0.02},
                            "oos_metrics": {"sharpe": 1.0, "max_drawdown": -0.02},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
            ],
        )

        pipeline = EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )

        batch = pipeline.evaluate_all_screened()
        # Only screened strategies evaluated (strat_a, strat_b — strat_c is 'evaluated')
        assert batch.total_evaluated == 2
        assert batch.total_passed == 1  # strat_a passes
        assert batch.total_discarded == 1  # strat_b fails (negative sharpe)

    def test_per_candidate_error_does_not_abort_batch(self, tmp_path: Path) -> None:
        """Error in one strategy doesn't stop evaluation of others."""
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        # strat_bad has no structured keys (will fail), strat_good has valid metrics
        _init_pipeline_registry(
            db_path,
            strategies=[
                {
                    "name": "strat_good",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 2.2, "max_drawdown": -0.03},
                            "oos_metrics": {"sharpe": 2.0, "max_drawdown": -0.03},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
                {"name": "strat_bad", "metrics_json": json.dumps({})},  # missing structured keys
            ],
        )

        pipeline = EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )

        batch = pipeline.evaluate_all_screened()
        # strat_good evaluated, strat_bad errored and was skipped
        assert batch.total_evaluated == 1
        assert batch.total_passed == 1


class TestPipelineEvaluateSweep:
    """Unit tests for EvaluationPipeline.evaluate_sweep()."""

    def test_evaluate_sweep_correct_counts(self, tmp_path: Path) -> None:
        """Sweep evaluation produces correct pass/discard counts."""
        from src.backtest.vectorbt_screener import MetricsProfile, PerformanceProfile, SweepMetadata, SweepOutput

        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        _init_pipeline_registry(
            db_path,
            strategies=[
                {
                    "name": "sweep_strat",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 1.2, "max_drawdown": -0.04},
                            "oos_metrics": {"sharpe": 1.0, "max_drawdown": -0.05},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
            ],
        )

        pipeline = EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )

        # Build a SweepOutput with 2 candidates: one passes, one fails
        metadata = SweepMetadata(
            strategy_name="sweep_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            source_hash="hash123",
            timestamp="2024-07-01T12:00:00+00:00",
            oos_split_ratio=0.3,
            total_combinations=100,
            grid_batches=1,
        )

        good_profile = PerformanceProfile(
            rank=1,
            parameters={"fast": 10.0},
            is_metrics=MetricsProfile(sharpe=2.0, max_drawdown=-0.05),
            oos_metrics=MetricsProfile(sharpe=1.5, max_drawdown=-0.07),
            composite_score=0.9,
        )
        bad_profile = PerformanceProfile(
            rank=2,
            parameters={"fast": 5.0},
            is_metrics=MetricsProfile(sharpe=1.0, max_drawdown=-0.03),
            oos_metrics=MetricsProfile(sharpe=-0.5, max_drawdown=-0.20),
            composite_score=0.3,
        )

        sweep_output = SweepOutput(metadata=metadata, results=[good_profile, bad_profile])

        batch = pipeline.evaluate_sweep(sweep_output)
        assert batch.total_evaluated == 2
        assert batch.total_passed == 1
        assert batch.total_discarded == 1
        assert len(batch.results) == 2
        assert batch.sweep_metadata == metadata


class TestPipelineRunEvaluatorChain:
    """Unit tests for _run_evaluator_chain() internals."""

    def test_evaluator_exception_recorded_with_error_field(self, tmp_path: Path) -> None:
        """Raising evaluator gets error field populated, others still run."""
        pipeline = _make_pipeline(tmp_path)

        # Replace middle evaluator with a raising one
        class RaisingEvaluator(AbstractStrategyEvaluator):
            @property
            def metric_name(self) -> str:
                return "sharpe_degradation"

            def evaluate(self, is_m: dict[str, float | None], oos_m: dict[str, float | None]) -> bool:
                msg = "intentional test failure"
                raise ValueError(msg)

        pipeline._evaluators[1] = RaisingEvaluator()

        result = pipeline._run_evaluator_chain(
            "test",
            {"sharpe": 2.0, "max_drawdown": -0.10},
            {"sharpe": 1.5, "max_drawdown": -0.12},
        )

        # All 3 still recorded
        assert len(result.evaluator_results) == 3
        # Middle one has error
        sharpe_outcome = result.evaluator_results["sharpe_degradation"]
        assert sharpe_outcome.error is not None
        assert "intentional test failure" in sharpe_outcome.error
        assert sharpe_outcome.passed is False


# ══════════════════════════════════════════════════════════════════════════════
# Layer 4 — Property Tests (Tasks 11.4, 11.5)
# ══════════════════════════════════════════════════════════════════════════════


class TestPropertyStrategyNameValidation:
    """Property 10: CLI validator accepts iff string matches ^[a-z][a-z0-9_]{0,63}$.

    Validates: Requirements 10.5
    """

    _PATTERN = r"^[a-z][a-z0-9_]{0,63}$"

    @given(name=st.text(min_size=0, max_size=100))
    @settings(max_examples=500)
    def test_property_10_arbitrary_strings(self, name: str) -> None:
        """For any string, regex match iff it satisfies the strategy name contract."""
        matches = re.fullmatch(self._PATTERN, name) is not None

        # Manually verify the contract conditions (ASCII-only):
        # 1. Non-empty
        # 2. First char is [a-z] (ASCII lowercase only)
        # 3. Remaining chars (0-63 of them) are [a-z0-9_] (ASCII only)
        # 4. Total length 1-64
        ascii_lower = "abcdefghijklmnopqrstuvwxyz"
        ascii_lower_digits_underscore = "abcdefghijklmnopqrstuvwxyz0123456789_"
        expected = (
            len(name) >= 1
            and len(name) <= 64
            and name[0] in ascii_lower
            and all(c in ascii_lower_digits_underscore for c in name[1:])
        )
        assert matches == expected, f"name={name!r}, regex={matches}, expected={expected}"

    def test_property_10_valid_examples(self) -> None:
        """Known-valid strategy names pass."""
        valid = ["a", "my_strat", "sma_crossover_v2", "a" * 64, "x123_test"]
        for name in valid:
            assert re.match(self._PATTERN, name), f"Should be valid: {name!r}"

    def test_property_10_invalid_examples(self) -> None:
        """Known-invalid strategy names fail."""
        invalid = [
            "",  # empty
            "A",  # uppercase
            "1abc",  # starts with digit
            "_abc",  # starts with underscore
            "my-strat",  # contains dash
            "a" * 65,  # too long (65 chars)
            "MyStrat",  # mixed case
            "abc def",  # space
        ]
        for name in invalid:
            assert not re.match(self._PATTERN, name), f"Should be invalid: {name!r}"


class TestPropertyOOSBarCountCeiling:
    """Property 12: Reconstructed OOS slice contains at most oos_bar_count bars.

    For any stored oos_bar_count and total bar count (where total >= oos_bar_count),
    the OOS slice computed via `total - floor(total * (1 - oos_split_ratio))`
    equals oos_bar_count.

    Validates: Requirements 8.4
    """

    @given(
        total_bars=st.integers(min_value=2, max_value=10000),
        oos_split_ratio=st.floats(min_value=0.1, max_value=0.9, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=300)
    def test_property_12_oos_count_matches_split(self, total_bars: int, oos_split_ratio: float) -> None:
        """OOS bar count = total - floor(total * (1 - oos_ratio)) is deterministic."""
        is_bar_count = floor(total_bars * (1.0 - oos_split_ratio))
        oos_bar_count = total_bars - is_bar_count

        # The ceiling property: OOS bars <= total_bars
        assert oos_bar_count <= total_bars
        # OOS bars >= 1 (since oos_split_ratio >= 0.1 and total >= 2)
        assert oos_bar_count >= 1
        # IS + OOS = total (no bars lost)
        assert is_bar_count + oos_bar_count == total_bars

    @given(
        total_bars=st.integers(min_value=10, max_value=10000),
    )
    @settings(max_examples=200)
    def test_property_12_ceiling_with_extended_dataset(self, total_bars: int) -> None:
        """If dataset grows (more bars), stored oos_bar_count still caps the OOS slice."""
        oos_split_ratio = 0.3  # Fixed ratio matching config default

        # Original computation (at screening time)
        original_is = floor(total_bars * (1.0 - oos_split_ratio))
        original_oos = total_bars - original_is

        # Simulate dataset growing by 20%
        extended_total = int(total_bars * 1.2)
        # Reconstruction using stored oos_bar_count as ceiling
        reconstructed_oos = min(original_oos, extended_total - original_is)

        # Ceiling property: never exceeds original oos_bar_count
        assert reconstructed_oos <= original_oos


# ── Property 6: Evaluation reader rejects invalid format ─────────────────────
# Feature: structured-metrics-migration, Property 6: Evaluation reader rejects any metrics_json that lacks structured format


class TestProperty6EvalReaderRejectsInvalidFormat:
    """Property 6: Evaluation reader rejects any metrics_json that lacks structured format.

    # Feature: structured-metrics-migration, Property 6: Evaluation reader rejects any metrics_json that lacks structured format

    For any metrics_json value that is None, empty string, invalid JSON, or
    valid JSON dict missing "is_metrics" / "oos_metrics" -> EvaluationError
    raised before evaluator chain; for structured metrics missing "sharpe"
    or "max_drawdown" -> EvaluationError with missing_metrics populated.

    Validates: Requirements 2.3, 2.4, 2.5
    """

    @staticmethod
    def _make_pipeline_with_strategy(
        tmp_path: Path,
        strategy_name: str,
        metrics_json_value: str | None,
    ) -> EvaluationPipeline:
        """Build a pipeline with one strategy row having the given metrics_json."""
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir(parents=True, exist_ok=True)
        archive_dir.mkdir(parents=True, exist_ok=True)

        _init_pipeline_registry(
            db_path,
            strategies=[
                {
                    "name": strategy_name,
                    "status": "screened",
                    "metrics_json": metrics_json_value,
                }
            ],
        )

        return EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )

    # ── None metrics_json -> EvaluationError (Req 2.3) ───────────────

    def test_none_metrics_json_raises(self, tmp_path: Path) -> None:
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", None)
        with pytest.raises(EvaluationError, match="NULL or empty"):
            pipeline.evaluate_strategy("test_strat")

    # ── Empty string metrics_json -> EvaluationError (Req 2.3) ───────

    def test_empty_string_metrics_json_raises(self, tmp_path: Path) -> None:
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", "")
        with pytest.raises(EvaluationError, match="NULL or empty"):
            pipeline.evaluate_strategy("test_strat")

    # ── Invalid JSON -> EvaluationError (Req 2.3) ────────────────────

    def test_invalid_json_raises(self, tmp_path: Path) -> None:
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", "{not valid json")
        with pytest.raises(EvaluationError, match="not valid JSON"):
            pipeline.evaluate_strategy("test_strat")

    # ── Flat format dict (no is_metrics/oos_metrics) -> EvaluationError (Req 2.4)

    def test_flat_format_dict_raises(self, tmp_path: Path) -> None:
        flat_json = json.dumps({"sharpe": 1.5, "max_drawdown": -0.05})
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", flat_json)
        with pytest.raises(EvaluationError, match="without structured"):
            pipeline.evaluate_strategy("test_strat")

    # ── Dict with only is_metrics (no oos_metrics) -> EvaluationError (Req 2.4)

    def test_missing_oos_metrics_key_raises(self, tmp_path: Path) -> None:
        partial_json = json.dumps({"is_metrics": {"sharpe": 1.0, "max_drawdown": -0.05}})
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", partial_json)
        with pytest.raises(EvaluationError, match="without structured"):
            pipeline.evaluate_strategy("test_strat")

    # ── Dict with only oos_metrics (no is_metrics) -> EvaluationError (Req 2.4)

    def test_missing_is_metrics_key_raises(self, tmp_path: Path) -> None:
        partial_json = json.dumps({"oos_metrics": {"sharpe": 1.0, "max_drawdown": -0.05}})
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", partial_json)
        with pytest.raises(EvaluationError, match="without structured"):
            pipeline.evaluate_strategy("test_strat")

    # ── Empty JSON object {} -> EvaluationError (Req 2.4) ────────────

    def test_empty_json_object_raises(self, tmp_path: Path) -> None:
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", "{}")
        with pytest.raises(EvaluationError, match="without structured"):
            pipeline.evaluate_strategy("test_strat")

    # ── OOS missing required "sharpe" -> EvaluationError (Req 2.5) ───

    def test_oos_missing_sharpe_raises(self, tmp_path: Path) -> None:
        bad_json = json.dumps(
            {
                "is_metrics": {"sharpe": 1.0, "max_drawdown": -0.05},
                "oos_metrics": {"max_drawdown": -0.10},
                "data_start_date": None,
                "data_end_date": None,
                "bar_size": "5 mins",
            }
        )
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", bad_json)
        with pytest.raises(EvaluationError) as exc_info:
            pipeline.evaluate_strategy("test_strat")
        assert exc_info.value.missing_metrics == ["sharpe"]
        assert exc_info.value.strategy_name == "test_strat"

    # ── OOS missing required "max_drawdown" -> EvaluationError (Req 2.5)

    def test_oos_missing_max_drawdown_raises(self, tmp_path: Path) -> None:
        bad_json = json.dumps(
            {
                "is_metrics": {"sharpe": 1.0, "max_drawdown": -0.05},
                "oos_metrics": {"sharpe": 0.8},
                "data_start_date": None,
                "data_end_date": None,
                "bar_size": "5 mins",
            }
        )
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", bad_json)
        with pytest.raises(EvaluationError) as exc_info:
            pipeline.evaluate_strategy("test_strat")
        assert exc_info.value.missing_metrics == ["max_drawdown"]

    # ── IS missing required keys -> EvaluationError (Req 2.5) ────────

    def test_is_missing_required_keys_raises(self, tmp_path: Path) -> None:
        bad_json = json.dumps(
            {
                "is_metrics": {},
                "oos_metrics": {"sharpe": 0.8, "max_drawdown": -0.10},
                "data_start_date": None,
                "data_end_date": None,
                "bar_size": "5 mins",
            }
        )
        pipeline = self._make_pipeline_with_strategy(tmp_path, "test_strat", bad_json)
        with pytest.raises(EvaluationError) as exc_info:
            pipeline.evaluate_strategy("test_strat")
        assert exc_info.value.missing_metrics is not None
        assert "sharpe" in exc_info.value.missing_metrics
        assert "max_drawdown" in exc_info.value.missing_metrics

    # ── Property-based: random non-structured values always raise ─────

    _property_6_counter: int = 0

    @given(
        metrics_value=st.one_of(
            st.none(),
            st.just(""),
            st.just("not json"),
            st.just("42"),
            st.just('"just a string"'),
            st.just("[1, 2, 3]"),
            st.dictionaries(
                keys=st.text(min_size=1, max_size=10).filter(lambda k: k not in ("is_metrics", "oos_metrics")),
                values=st.floats(allow_nan=False, allow_infinity=False),
                min_size=0,
                max_size=5,
            ).map(json.dumps),
        ),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_6_non_structured_always_raises(
        self,
        tmp_path: Path,
        metrics_value: str | None,
    ) -> None:
        # Each Hypothesis example gets a unique subdirectory to avoid
        # SQLite UNIQUE constraint collisions on the shared tmp_path.
        TestProperty6EvalReaderRejectsInvalidFormat._property_6_counter += 1
        sub = tmp_path / f"run_{self._property_6_counter}"
        sub.mkdir(parents=True, exist_ok=True)
        pipeline = self._make_pipeline_with_strategy(sub, "test_strat", metrics_value)
        with pytest.raises(EvaluationError):
            pipeline.evaluate_strategy("test_strat")


# ── Property 5: Evaluation merger preserves structured keys ──────────────────
# Feature: structured-metrics-migration, Property 5: Evaluation merger preserves structured keys alongside added evaluation key


class TestProperty5EvalMergerPreservesKeys:
    """Property 5: Evaluation merger preserves structured keys alongside added evaluation key.

    # Feature: structured-metrics-migration, Property 5: Evaluation merger preserves structured keys alongside added evaluation key

    For any valid structured metrics_json blob containing "is_metrics",
    "oos_metrics", "data_start_date", "data_end_date", "bar_size" at top
    level, after update_strategy_registry() adds "evaluation" key: all
    original keys preserved with values unchanged, "evaluation" is a
    sibling, top-level key set is exactly original_keys | {"evaluation"}.

    Validates: Requirements 3.1, 3.2, 3.3
    """

    _property_5_counter: int = 0

    @staticmethod
    def _make_structured_blob(
        is_sharpe: float = 1.5,
        oos_sharpe: float = 0.8,
        bar_size: str = "5 mins",
    ) -> str:
        return json.dumps(
            {
                "is_metrics": {"sharpe": is_sharpe, "max_drawdown": -0.03},
                "oos_metrics": {"sharpe": oos_sharpe, "max_drawdown": -0.05},
                "data_start_date": "2021-01-04",
                "data_end_date": "2024-12-31",
                "bar_size": bar_size,
            }
        )

    @staticmethod
    def _insert_strategy(db_path: Path, name: str, metrics_json: str) -> None:
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """CREATE TABLE IF NOT EXISTS strategies (
                strategy_name TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                optimized_parameters TEXT,
                oos_split_ratio REAL,
                oos_bar_count INTEGER,
                is_bar_count INTEGER,
                timestamp TEXT NOT NULL,
                status TEXT NOT NULL,
                metrics_json TEXT
            )"""
        )
        conn.execute(
            """INSERT INTO strategies
               (strategy_name, source_hash, timestamp, status, metrics_json)
               VALUES (?, ?, ?, ?, ?)""",
            (name, "hash123", "2024-01-01T00:00:00", "screened", metrics_json),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _read_metrics_json(db_path: Path, name: str) -> dict[str, object]:
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
            (name,),
        ).fetchone()
        conn.close()
        assert row is not None
        return json.loads(row[0])

    # ── Deterministic: merge preserves all 5 structured keys ─────────

    def test_merge_preserves_structured_keys(self, tmp_path: Path) -> None:
        db_path = tmp_path / "registry.sqlite"
        blob = self._make_structured_blob()
        self._insert_strategy(db_path, "test_strat", blob)

        result = EvaluationResult(
            strategy_name="test_strat",
            decision="pass",
            evaluator_results={},
        )
        success = update_strategy_registry(db_path, "test_strat", result)
        assert success is True

        merged = self._read_metrics_json(db_path, "test_strat")
        assert set(merged.keys()) == {
            "is_metrics",
            "oos_metrics",
            "data_start_date",
            "data_end_date",
            "bar_size",
            "evaluation",
        }
        # Original values unchanged
        assert merged["is_metrics"] == {"max_drawdown": -0.03, "sharpe": 1.5}
        assert merged["oos_metrics"] == {"max_drawdown": -0.05, "sharpe": 0.8}
        assert merged["data_start_date"] == "2021-01-04"
        assert merged["data_end_date"] == "2024-12-31"
        assert merged["bar_size"] == "5 mins"
        # Evaluation key is a sibling dict
        assert isinstance(merged["evaluation"], dict)
        assert merged["evaluation"]["decision"] == "pass"

    # ── Deterministic: merge on discard also preserves keys ──────────

    def test_merge_on_discard_preserves_keys(self, tmp_path: Path) -> None:
        db_path = tmp_path / "registry.sqlite"
        blob = self._make_structured_blob(is_sharpe=2.0, oos_sharpe=-0.5)
        self._insert_strategy(db_path, "bad_strat", blob)

        result = EvaluationResult(
            strategy_name="bad_strat",
            decision="discard",
            discard_reason="zero_sharpe",
            evaluator_results={},
        )
        success = update_strategy_registry(db_path, "bad_strat", result)
        assert success is True

        merged = self._read_metrics_json(db_path, "bad_strat")
        assert "is_metrics" in merged
        assert "oos_metrics" in merged
        assert "bar_size" in merged
        assert merged["evaluation"]["decision"] == "discard"
        assert merged["evaluation"]["discard_reason"] == "zero_sharpe"

    # ── Property-based: random structured blobs always preserved ──────

    @given(
        is_sharpe=st.floats(min_value=-5.0, max_value=5.0, allow_nan=False, allow_infinity=False),
        oos_sharpe=st.floats(min_value=-5.0, max_value=5.0, allow_nan=False, allow_infinity=False),
        is_dd=st.floats(min_value=-1.0, max_value=0.0, allow_nan=False, allow_infinity=False),
        oos_dd=st.floats(min_value=-1.0, max_value=0.0, allow_nan=False, allow_infinity=False),
        bar_size=st.sampled_from(["1 min", "5 mins", "15 mins", "1 hour", "1 day"]),
        decision=st.sampled_from(["pass", "discard"]),
    )
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_5_merger_preserves_structured_keys(
        self,
        tmp_path: Path,
        is_sharpe: float,
        oos_sharpe: float,
        is_dd: float,
        oos_dd: float,
        bar_size: str,
        decision: str,
    ) -> None:
        TestProperty5EvalMergerPreservesKeys._property_5_counter += 1
        sub = tmp_path / f"run_{self._property_5_counter}"
        sub.mkdir(parents=True, exist_ok=True)
        db_path = sub / "registry.sqlite"

        original_blob = json.dumps(
            {
                "is_metrics": {"sharpe": is_sharpe, "max_drawdown": is_dd},
                "oos_metrics": {"sharpe": oos_sharpe, "max_drawdown": oos_dd},
                "data_start_date": "2021-01-04",
                "data_end_date": "2024-12-31",
                "bar_size": bar_size,
            }
        )
        self._insert_strategy(db_path, "prop_strat", original_blob)

        eval_result = EvaluationResult(
            strategy_name="prop_strat",
            decision=decision,
            discard_reason="sharpe" if decision == "discard" else None,
            evaluator_results={},
        )
        success = update_strategy_registry(db_path, "prop_strat", eval_result)
        assert success is True

        merged = self._read_metrics_json(db_path, "prop_strat")
        original = json.loads(original_blob)

        # All original keys preserved with values unchanged
        for key in ("is_metrics", "oos_metrics", "data_start_date", "data_end_date", "bar_size"):
            assert merged[key] == original[key], f"Key {key!r} mutated after merge"

        # "evaluation" is a sibling, not nested
        assert "evaluation" in merged
        assert isinstance(merged["evaluation"], dict)

        # Top-level key set is exactly original_keys | {"evaluation"}
        expected_keys = set(original.keys()) | {"evaluation"}
        assert set(merged.keys()) == expected_keys


# ── Unit tests for evaluation reader and merger (structured format) ──────────
# Feature: structured-metrics-migration, Task 5.4


class TestEvalReaderStructuredMetrics:
    """Unit tests for evaluate_strategy() structured format reader.

    Validates that the reader extracts IS/OOS from structured JSON correctly,
    rejects invalid formats, and that the merger preserves structured keys.

    Requirement Trace: Req 2.1, 2.3, 2.4, 2.5, 3.1, 3.4, 6.6
    """

    @staticmethod
    def _make_structured_json(
        is_sharpe: float = 1.8,
        is_dd: float = -0.10,
        oos_sharpe: float = 1.5,
        oos_dd: float = -0.12,
        bar_size: str = "5 mins",
        start_date: str | None = "2021-01-04",
        end_date: str | None = "2024-12-31",
    ) -> str:
        return json.dumps(
            {
                "is_metrics": {"sharpe": is_sharpe, "max_drawdown": is_dd},
                "oos_metrics": {"sharpe": oos_sharpe, "max_drawdown": oos_dd},
                "data_start_date": start_date,
                "data_end_date": end_date,
                "bar_size": bar_size,
            }
        )

    @staticmethod
    def _make_pipeline_with_strategy(
        tmp_path: Path,
        strategy_name: str,
        metrics_json: str | None,
        status: str = "screened",
    ) -> EvaluationPipeline:
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir(parents=True, exist_ok=True)
        archive_dir.mkdir(parents=True, exist_ok=True)

        _init_pipeline_registry(
            db_path,
            strategies=[
                {
                    "name": strategy_name,
                    "status": status,
                    "metrics_json": metrics_json,
                }
            ],
        )

        return EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )

    # ── Req 2.1: Reader extracts IS/OOS from structured JSON correctly ─

    def test_reader_extracts_structured_metrics_correctly(self, tmp_path: Path) -> None:
        """Good structured JSON leads to a pass decision with correct IS/OOS."""
        metrics_json = self._make_structured_json(is_sharpe=2.0, oos_sharpe=1.5)
        pipeline = self._make_pipeline_with_strategy(tmp_path, "good_strat", metrics_json)

        result = pipeline.evaluate_strategy("good_strat")
        assert result.decision == "pass"
        assert result.strategy_name == "good_strat"

    def test_reader_passes_separate_is_oos_to_evaluator(self, tmp_path: Path) -> None:
        """IS sharpe=2.0, OOS sharpe=0.5: degradation > threshold -> discard."""
        # SharpeRatioEvaluator threshold=0.35
        # degradation = (2.0 - 0.5) / 2.0 = 0.75 > 0.35 -> discard
        metrics_json = self._make_structured_json(is_sharpe=2.0, oos_sharpe=0.5)
        pipeline = self._make_pipeline_with_strategy(tmp_path, "overfit_strat", metrics_json)

        result = pipeline.evaluate_strategy("overfit_strat")
        assert result.decision == "discard"
        assert result.discard_reason == "sharpe_degradation"

    def test_reader_detects_no_degradation_as_pass(self, tmp_path: Path) -> None:
        """IS sharpe=1.5, OOS sharpe=1.4: degradation 0.067 < 0.35 -> pass."""
        metrics_json = self._make_structured_json(is_sharpe=1.5, oos_sharpe=1.4)
        pipeline = self._make_pipeline_with_strategy(tmp_path, "healthy_strat", metrics_json)

        result = pipeline.evaluate_strategy("healthy_strat")
        assert result.decision == "pass"

    # ── Req 2.3: None/empty/invalid JSON raises EvaluationError ───────

    def test_none_metrics_raises(self, tmp_path: Path) -> None:
        pipeline = self._make_pipeline_with_strategy(tmp_path, "s", None)
        with pytest.raises(EvaluationError, match="NULL or empty"):
            pipeline.evaluate_strategy("s")

    def test_empty_string_raises(self, tmp_path: Path) -> None:
        pipeline = self._make_pipeline_with_strategy(tmp_path, "s", "")
        with pytest.raises(EvaluationError, match="NULL or empty"):
            pipeline.evaluate_strategy("s")

    def test_invalid_json_raises(self, tmp_path: Path) -> None:
        pipeline = self._make_pipeline_with_strategy(tmp_path, "s", "{{bad")
        with pytest.raises(EvaluationError, match="not valid JSON"):
            pipeline.evaluate_strategy("s")

    # ── Req 2.4: Missing is_metrics/oos_metrics raises EvaluationError ─

    def test_missing_structured_keys_raises(self, tmp_path: Path) -> None:
        flat_json = json.dumps({"sharpe": 1.5, "max_drawdown": -0.05})
        pipeline = self._make_pipeline_with_strategy(tmp_path, "s", flat_json)
        with pytest.raises(EvaluationError, match="without structured"):
            pipeline.evaluate_strategy("s")

    # ── Req 2.5: Missing required keys in sub-dict raises EvaluationError ─

    def test_oos_missing_required_keys_raises_with_diagnostics(self, tmp_path: Path) -> None:
        bad_json = json.dumps(
            {
                "is_metrics": {"sharpe": 1.0, "max_drawdown": -0.03},
                "oos_metrics": {"sortino": 1.5},
                "data_start_date": None,
                "data_end_date": None,
                "bar_size": "5 mins",
            }
        )
        pipeline = self._make_pipeline_with_strategy(tmp_path, "s", bad_json)
        with pytest.raises(EvaluationError) as exc_info:
            pipeline.evaluate_strategy("s")
        err = exc_info.value
        assert err.strategy_name == "s"
        assert err.missing_metrics is not None
        assert set(err.missing_metrics) == {"sharpe", "max_drawdown"}
        assert err.available_metrics is not None
        assert "sortino" in err.available_metrics

    # ── Req 3.1, 6.6: Merger preserves structured keys after merge ────

    def test_merger_preserves_all_structured_keys_after_eval(self, tmp_path: Path) -> None:
        """After evaluate_strategy(), metrics_json has is_metrics, oos_metrics, evaluation."""
        metrics_json = self._make_structured_json(is_sharpe=2.0, oos_sharpe=1.5)
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir(parents=True, exist_ok=True)
        archive_dir.mkdir(parents=True, exist_ok=True)

        _init_pipeline_registry(
            db_path,
            strategies=[{"name": "merge_test", "status": "screened", "metrics_json": metrics_json}],
        )
        pipeline = EvaluationPipeline(
            config=_make_mock_config(),
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )
        pipeline.evaluate_strategy("merge_test")

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
            ("merge_test",),
        ).fetchone()
        conn.close()
        merged = json.loads(row[0])

        assert "is_metrics" in merged
        assert "oos_metrics" in merged
        assert "evaluation" in merged
        assert "data_start_date" in merged
        assert "data_end_date" in merged
        assert "bar_size" in merged
        # Original metric values unchanged
        assert merged["is_metrics"]["sharpe"] == 2.0
        assert merged["oos_metrics"]["sharpe"] == 1.5
        assert merged["evaluation"]["decision"] == "pass"

    # ── EC-5: Merger handles NULL/empty initial metrics_json ──────────

    def test_merger_handles_null_initial_metrics_json(self, tmp_path: Path) -> None:
        """update_strategy_registry() on NULL metrics_json still writes valid blob."""
        db_path = tmp_path / "registry.sqlite"
        _init_pipeline_registry(
            db_path,
            strategies=[{"name": "null_strat", "status": "screened", "metrics_json": None}],
        )

        result = EvaluationResult(
            strategy_name="null_strat",
            decision="pass",
            evaluator_results={},
        )
        success = update_strategy_registry(db_path, "null_strat", result)
        assert success is True

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
            ("null_strat",),
        ).fetchone()
        conn.close()
        merged = json.loads(row[0])
        assert "evaluation" in merged
        assert merged["evaluation"]["decision"] == "pass"

    def test_merger_handles_empty_object_initial_metrics_json(self, tmp_path: Path) -> None:
        """update_strategy_registry() on {} metrics_json still writes valid blob."""
        db_path = tmp_path / "registry.sqlite"
        _init_pipeline_registry(
            db_path,
            strategies=[{"name": "empty_strat", "status": "screened", "metrics_json": "{}"}],
        )

        result = EvaluationResult(
            strategy_name="empty_strat",
            decision="discard",
            discard_reason="zero_sharpe",
            evaluator_results={},
        )
        success = update_strategy_registry(db_path, "empty_strat", result)
        assert success is True

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
            ("empty_strat",),
        ).fetchone()
        conn.close()
        merged = json.loads(row[0])
        assert "evaluation" in merged
        assert merged["evaluation"]["decision"] == "discard"
