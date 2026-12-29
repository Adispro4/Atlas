"""Unit and property tests for TurnoverEvaluator (Feature 8.1)."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest.evaluation import (
    EVALUATOR_REGISTRY,
    TurnoverEvaluator,
)


# ---------------------------------------------------------------------------
# Property 10: TurnoverEvaluator Threshold Comparison
# Feature: universe-strategy-backtest-adapter, Property 10: TurnoverEvaluator threshold comparison
# ---------------------------------------------------------------------------


@given(
    val=st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    threshold=st.floats(min_value=0.1, max_value=50.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=300)
def test_property_10_threshold_comparison(val: float, threshold: float) -> None:
    """evaluate() returns True iff annualized_turnover > threshold."""
    evaluator = TurnoverEvaluator(threshold=threshold)
    oos = {"annualized_turnover": val}
    result = evaluator.evaluate({}, oos)
    assert result == (val > threshold)


def test_property_10_missing_key_returns_false() -> None:
    """Missing annualized_turnover key returns False (pass)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {}) is False


def test_property_10_none_value_returns_false() -> None:
    """None value returns False (pass)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {"annualized_turnover": None}) is False


def test_property_10_nan_value_returns_false() -> None:
    """NaN value returns False (pass)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {"annualized_turnover": float("nan")}) is False


def test_property_10_inf_value_returns_false() -> None:
    """Inf value returns False (pass)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {"annualized_turnover": float("inf")}) is False


def test_property_10_negative_inf_returns_false() -> None:
    """-Inf value returns False (pass)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {"annualized_turnover": float("-inf")}) is False


def test_property_10_at_threshold_returns_false() -> None:
    """Value exactly at threshold returns False (not strictly greater)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {"annualized_turnover": 12.0}) is False


def test_property_10_above_threshold_returns_true() -> None:
    """Value above threshold returns True (discard)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {"annualized_turnover": 12.1}) is True


def test_property_10_below_threshold_returns_false() -> None:
    """Value below threshold returns False (pass)."""
    evaluator = TurnoverEvaluator(threshold=12.0)
    assert evaluator.evaluate({}, {"annualized_turnover": 5.0}) is False


# ---------------------------------------------------------------------------
# TurnoverEvaluator interface tests
# ---------------------------------------------------------------------------


def test_metric_name() -> None:
    """metric_name property returns 'turnover'."""
    assert TurnoverEvaluator().metric_name == "turnover"


def test_default_threshold() -> None:
    """Default threshold is 12.0."""
    assert TurnoverEvaluator().threshold == 12.0


def test_custom_threshold() -> None:
    """Custom threshold is stored correctly."""
    assert TurnoverEvaluator(threshold=5.0).threshold == 5.0


def test_in_sample_metrics_ignored() -> None:
    """in_sample_metrics are ignored (evaluator is OOS-only)."""
    evaluator = TurnoverEvaluator(threshold=10.0)
    # Even if IS has high turnover, it doesn't matter
    is_metrics: dict[str, float | None] = {"annualized_turnover": 100.0}
    oos_metrics: dict[str, float | None] = {"annualized_turnover": 5.0}
    assert evaluator.evaluate(is_metrics, oos_metrics) is False


# ---------------------------------------------------------------------------
# EVALUATOR_REGISTRY integration
# ---------------------------------------------------------------------------


def test_turnover_in_registry() -> None:
    """TurnoverEvaluator is registered under 'turnover' key."""
    assert "turnover" in EVALUATOR_REGISTRY
    assert EVALUATOR_REGISTRY["turnover"] is TurnoverEvaluator


def test_registry_has_four_evaluators() -> None:
    """Registry contains exactly 4 evaluators after Feature 8.1."""
    assert len(EVALUATOR_REGISTRY) == 4
