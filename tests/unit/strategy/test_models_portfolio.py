"""Unit and property tests for PortfolioTarget and PortfolioTargetDict (Feature 8.1)."""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.strategy.models import PortfolioTarget, PortfolioTargetDict


# ── Hypothesis composite strategies ──────────────────────────────────────────


@st.composite
def valid_positions(draw: st.DrawFn) -> dict[str, float]:
    """Generate a valid positions dict: 0-20 entries, non-negative finite weights summing to at most 1.0."""
    n = draw(st.integers(min_value=0, max_value=20))
    if n == 0:
        return {}
    symbols = draw(
        st.lists(
            st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=1, max_size=5),
            min_size=n,
            max_size=n,
            unique=True,
        )
    )
    # Each weight ≤ 1/n guarantees sum ≤ 1.0
    max_weight = 1.0 / max(n, 1)
    weights = draw(
        st.lists(
            st.floats(min_value=0.0, max_value=max_weight, allow_nan=False, allow_infinity=False),
            min_size=n,
            max_size=n,
        )
    )
    return dict(zip(symbols, weights, strict=False))


# ── Property 1 tests ─────────────────────────────────────────────────────────
# Feature: universe-strategy-backtest-adapter, Property 1: PortfolioTarget round-trip serialization


@given(
    positions=valid_positions(),
    confidence=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=200)
def test_property_1_round_trip_serialization(
    positions: dict[str, float],
    confidence: float,
) -> None:
    """For any valid PortfolioTarget, model_dump() → model_validate() produces an equivalent object."""
    metadata: dict[str, object] = {"source": "test", "rank": 1}
    pt = PortfolioTarget(positions=positions, confidence=confidence, metadata=metadata)

    dumped = pt.model_dump()
    restored = PortfolioTarget.model_validate(dumped)

    assert restored.positions == pt.positions
    assert restored.confidence == pt.confidence
    assert restored.metadata == pt.metadata


def test_property_1_empty_positions_round_trip() -> None:
    """Go-to-cash PortfolioTarget round-trips cleanly."""
    pt = PortfolioTarget(positions={}, confidence=0.0, metadata={"reason": "cash"})
    dumped = pt.model_dump()
    restored = PortfolioTarget.model_validate(dumped)
    assert restored.positions == {}
    assert restored.confidence == 0.0


# ── Property 2 tests ─────────────────────────────────────────────────────────
# Feature: universe-strategy-backtest-adapter, Property 2: PortfolioTarget weight constraint invariants


@given(positions=valid_positions())
@settings(max_examples=200)
def test_property_2_valid_weights_accepted(positions: dict[str, float]) -> None:
    """Valid positions (non-negative, finite, sum ≤ 1.0) pass validation."""
    pt = PortfolioTarget(positions=positions, confidence=0.5, metadata={})
    for weight in pt.positions.values():
        assert weight >= 0.0
        assert math.isfinite(weight)
    assert sum(pt.positions.values()) <= 1.0 + 1e-9


def test_property_2_negative_weight_rejected() -> None:
    """Negative weights are rejected."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={"AAPL": -0.1}, confidence=0.5, metadata={})


def test_property_2_nan_weight_rejected() -> None:
    """NaN weights are rejected."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={"AAPL": float("nan")}, confidence=0.5, metadata={})


def test_property_2_inf_weight_rejected() -> None:
    """Inf weights are rejected."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={"AAPL": float("inf")}, confidence=0.5, metadata={})


def test_property_2_negative_inf_weight_rejected() -> None:
    """Negative Inf weights are rejected."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={"AAPL": float("-inf")}, confidence=0.5, metadata={})


def test_property_2_sum_exceeds_one_rejected() -> None:
    """Weight sum > 1.0 is rejected."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={"AAPL": 0.6, "MSFT": 0.6}, confidence=0.5, metadata={})


def test_property_2_empty_key_rejected() -> None:
    """Empty string key is rejected."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={"": 0.5}, confidence=0.5, metadata={})


def test_property_2_over_500_entries_rejected() -> None:
    """More than 500 position entries are rejected."""
    positions = {f"SYM_{i:04d}": 0.001 for i in range(501)}
    with pytest.raises(ValidationError):
        PortfolioTarget(positions=positions, confidence=0.5, metadata={})


def test_property_2_empty_positions_accepted() -> None:
    """Empty positions dict (go-to-cash) is valid."""
    pt = PortfolioTarget(positions={}, confidence=0.0, metadata={})
    assert pt.positions == {}
    assert sum(pt.positions.values()) == 0.0


def test_property_2_string_confidence_rejected_strict_mode() -> None:
    """String confidence is rejected in strict mode (must be float, no coercion)."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={}, confidence="0.5", metadata={})  # type: ignore[arg-type]


def test_property_2_confidence_out_of_range_rejected() -> None:
    """Confidence outside [0.0, 1.0] is rejected."""
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={}, confidence=1.5, metadata={})
    with pytest.raises(ValidationError):
        PortfolioTarget(positions={}, confidence=-0.1, metadata={})


def test_property_2_exactly_500_entries_accepted() -> None:
    """Exactly 500 entries is the upper limit and should be accepted."""
    positions = {f"S{i:04d}": 0.001 for i in range(500)}
    pt = PortfolioTarget(positions=positions, confidence=0.5, metadata={})
    assert len(pt.positions) == 500


def test_property_2_weight_sum_at_boundary_accepted() -> None:
    """Weights summing to exactly 1.0 are accepted."""
    pt = PortfolioTarget(positions={"A": 0.5, "B": 0.5}, confidence=0.5, metadata={})
    assert math.isclose(sum(pt.positions.values()), 1.0)


def test_portfolio_target_is_frozen() -> None:
    """PortfolioTarget is frozen — attribute assignment raises."""
    pt = PortfolioTarget(positions={"AAPL": 0.5}, confidence=0.5, metadata={})
    with pytest.raises(ValidationError):
        pt.confidence = 0.9  # type: ignore[misc]


def test_portfolio_target_dict_is_typed_dict() -> None:
    """PortfolioTargetDict is a TypedDict (static typing companion)."""
    d: PortfolioTargetDict = {"positions": {"AAPL": 0.5}, "confidence": 0.8, "metadata": {}}
    assert d["positions"] == {"AAPL": 0.5}
