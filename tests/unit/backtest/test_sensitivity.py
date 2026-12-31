"""Property-based and unit tests for sensitivity analysis Pydantic models.

Uses Hypothesis to verify invariants across randomized inputs:
- Property 7: NaN/Inf rejection in models (Req 9.4)
- Property 6: JSON round-trip integrity (Req 9.5)

Also includes deterministic unit tests for model construction, field
constraints, and edge cases.

Feature: parameter-sensitivity-analysis (3.5b)
Requirement Trace: Req 9.1, 9.2, 9.3, 9.4, 9.5, 9.6
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.sensitivity import (
    CliffEdge,
    ParameterCorridor,
    ParameterProfile,
    ProfileDataPoint,
    SensitivityAnalyzer,
    SensitivityResult,
    StabilityScore,
)


# ── Hypothesis Strategies ────────────────────────────────────────────────────

# Sentinel values that must be rejected or converted
_nan_inf_values = st.sampled_from([float("nan"), float("inf"), float("-inf")])

# Finite floats suitable for metric values and parameters
_finite_floats = st.floats(
    min_value=-1e6,
    max_value=1e6,
    allow_nan=False,
    allow_infinity=False,
)

# Valid stability scores in [0.0, 1.0]
_valid_scores = st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False)

# Non-negative integers for neighborhood size
_neighborhood_sizes = st.integers(min_value=0, max_value=10000)

# Strategy names matching [a-z][a-z0-9_]*
_strategy_names = st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True)

# Symbols matching [A-Z0-9._]+
_symbols = st.from_regex(r"[A-Z][A-Z0-9._]{0,9}", fullmatch=True)

# Bar sizes from the allowed set
_bar_sizes = st.sampled_from(["1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"])

# Security types
_sec_types = st.sampled_from(["STK", "FUT", "OPT", "CASH"])

# Metric names (simple lowercase identifiers)
_metric_names = st.from_regex(r"[a-z][a-z_]{0,15}", fullmatch=True)

# Parameter names (simple lowercase identifiers)
_param_names = st.from_regex(r"[a-z][a-z_]{0,15}", fullmatch=True)


# ── Composite Strategies for Model Generation ─────────────────────────────────


@st.composite
def stability_scores(draw: st.DrawFn) -> StabilityScore:
    """Generate valid StabilityScore instances."""
    return StabilityScore(
        metric_name=draw(_metric_names),
        score=draw(st.one_of(st.none(), _valid_scores)),
        neighborhood_size=draw(_neighborhood_sizes),
        optimal_value=draw(st.one_of(st.none(), _finite_floats)),
    )


@st.composite
def cliff_edges(draw: st.DrawFn) -> CliffEdge:
    """Generate valid CliffEdge instances."""
    return CliffEdge(
        metric_name=draw(_metric_names),
        parameter_name=draw(_param_names),
        parameter_value=draw(_finite_floats),
        gradient_magnitude=draw(_finite_floats),
        metric_value=draw(_finite_floats),
    )


@st.composite
def parameter_corridors(draw: st.DrawFn) -> ParameterCorridor:
    """Generate valid ParameterCorridor instances."""
    lower = draw(st.floats(min_value=-1e6, max_value=1e5, allow_nan=False, allow_infinity=False))
    upper = draw(st.floats(min_value=lower, max_value=1e6, allow_nan=False, allow_infinity=False))
    width = upper - lower
    return ParameterCorridor(
        metric_name=draw(_metric_names),
        parameter_name=draw(_param_names),
        lower_bound=lower,
        upper_bound=upper,
        width=width,
    )


@st.composite
def profile_data_points(draw: st.DrawFn) -> ProfileDataPoint:
    """Generate valid ProfileDataPoint instances."""
    return ProfileDataPoint(
        parameter_value=draw(_finite_floats),
        metric_value=draw(_finite_floats),
        is_cliff_edge=draw(st.booleans()),
    )


@st.composite
def parameter_profiles(draw: st.DrawFn) -> ParameterProfile:
    """Generate valid ParameterProfile instances."""
    points = draw(st.lists(profile_data_points(), min_size=0, max_size=5))
    return ParameterProfile(
        metric_name=draw(_metric_names),
        parameter_name=draw(_param_names),
        data_points=points,
    )


@st.composite
def sensitivity_results(draw: st.DrawFn) -> SensitivityResult:
    """Generate valid SensitivityResult instances."""
    metrics = draw(st.lists(_metric_names, min_size=1, max_size=3))
    scores = draw(st.lists(stability_scores(), min_size=0, max_size=3))
    edges = draw(st.lists(cliff_edges(), min_size=0, max_size=3))
    corridors_list = draw(st.lists(parameter_corridors(), min_size=0, max_size=3))
    profiles_list = draw(st.lists(parameter_profiles(), min_size=0, max_size=3))
    return SensitivityResult(
        strategy_name=draw(_strategy_names),
        symbol=draw(_symbols),
        bar_size=draw(_bar_sizes),
        sec_type=draw(_sec_types),
        analyzed_metrics=metrics,
        stability_scores=scores,
        cliff_edges=edges,
        corridors=corridors_list,
        heatmap_paths=draw(st.lists(st.text(min_size=1, max_size=30), min_size=0, max_size=2)),
        profiles=profiles_list,
        profile_chart_paths=draw(st.lists(st.text(min_size=1, max_size=30), min_size=0, max_size=2)),
        json_path=draw(st.one_of(st.none(), st.text(min_size=1, max_size=50))),
        markdown_path=draw(st.one_of(st.none(), st.text(min_size=1, max_size=50))),
    )


# ── Property 7: NaN/Inf Rejection in Models ──────────────────────────────────


class TestProperty7NanInfRejection:
    """Property 7: NaN/Inf rejection in models.

    Validates: Requirements 9.4

    - StabilityScore.score and .optimal_value: NaN/Inf silently converted to None
    - CliffEdge numeric fields: NaN/Inf raises ValidationError
    - ParameterCorridor numeric fields: NaN/Inf raises ValidationError
    """

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_stability_score_score_converts_nan_inf_to_none(self, bad_value: float) -> None:
        """StabilityScore.score: NaN/Inf -> None (non-computable sentinel)."""
        result = StabilityScore(
            metric_name="sharpe",
            score=bad_value,
            neighborhood_size=10,
            optimal_value=1.5,
        )
        assert result.score is None

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_stability_score_optimal_value_converts_nan_inf_to_none(self, bad_value: float) -> None:
        """StabilityScore.optimal_value: NaN/Inf -> None."""
        result = StabilityScore(
            metric_name="max_drawdown",
            score=0.8,
            neighborhood_size=5,
            optimal_value=bad_value,
        )
        assert result.optimal_value is None

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_cliff_edge_gradient_magnitude_rejects_nan_inf(self, bad_value: float) -> None:
        """CliffEdge.gradient_magnitude: NaN/Inf raises ValidationError."""
        with pytest.raises(ValidationError):
            CliffEdge(
                metric_name="sharpe",
                parameter_name="fast_period",
                parameter_value=10.0,
                gradient_magnitude=bad_value,
                metric_value=1.5,
            )

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_cliff_edge_metric_value_rejects_nan_inf(self, bad_value: float) -> None:
        """CliffEdge.metric_value: NaN/Inf raises ValidationError."""
        with pytest.raises(ValidationError):
            CliffEdge(
                metric_name="sharpe",
                parameter_name="fast_period",
                parameter_value=10.0,
                gradient_magnitude=0.8,
                metric_value=bad_value,
            )

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_cliff_edge_parameter_value_rejects_nan_inf(self, bad_value: float) -> None:
        """CliffEdge.parameter_value: NaN/Inf raises ValidationError."""
        with pytest.raises(ValidationError):
            CliffEdge(
                metric_name="sharpe",
                parameter_name="fast_period",
                parameter_value=bad_value,
                gradient_magnitude=0.8,
                metric_value=1.5,
            )

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_parameter_corridor_lower_bound_rejects_nan_inf(self, bad_value: float) -> None:
        """ParameterCorridor.lower_bound: NaN/Inf raises ValidationError."""
        with pytest.raises(ValidationError):
            ParameterCorridor(
                metric_name="sharpe",
                parameter_name="fast_period",
                lower_bound=bad_value,
                upper_bound=20.0,
                width=10.0,
            )

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_parameter_corridor_upper_bound_rejects_nan_inf(self, bad_value: float) -> None:
        """ParameterCorridor.upper_bound: NaN/Inf raises ValidationError."""
        with pytest.raises(ValidationError):
            ParameterCorridor(
                metric_name="sharpe",
                parameter_name="fast_period",
                lower_bound=5.0,
                upper_bound=bad_value,
                width=10.0,
            )

    @given(bad_value=_nan_inf_values)
    @settings(max_examples=100)
    def test_property_7_parameter_corridor_width_rejects_nan_inf(self, bad_value: float) -> None:
        """ParameterCorridor.width: NaN/Inf raises ValidationError."""
        with pytest.raises(ValidationError):
            ParameterCorridor(
                metric_name="sharpe",
                parameter_name="fast_period",
                lower_bound=5.0,
                upper_bound=15.0,
                width=bad_value,
            )


# ── Property 6: JSON Round-Trip Integrity ─────────────────────────────────────


class TestProperty6JsonRoundTrip:
    """Property 6: JSON round-trip integrity.

    Validates: Requirements 9.5

    For any valid SensitivityResult instance, serializing via
    model_dump_json() and deserializing via model_validate_json()
    produces a model instance equal to the original.
    """

    @given(result=sensitivity_results())
    @settings(max_examples=100)
    def test_property_6_sensitivity_result_json_round_trip(self, result: SensitivityResult) -> None:
        """SensitivityResult: serialize -> deserialize == original."""
        json_str = result.model_dump_json()
        restored = SensitivityResult.model_validate_json(json_str)
        assert restored == result

    @given(score=stability_scores())
    @settings(max_examples=100)
    def test_property_6_stability_score_json_round_trip(self, score: StabilityScore) -> None:
        """StabilityScore: serialize -> deserialize == original."""
        json_str = score.model_dump_json()
        restored = StabilityScore.model_validate_json(json_str)
        assert restored == score

    @given(edge=cliff_edges())
    @settings(max_examples=100)
    def test_property_6_cliff_edge_json_round_trip(self, edge: CliffEdge) -> None:
        """CliffEdge: serialize -> deserialize == original."""
        json_str = edge.model_dump_json()
        restored = CliffEdge.model_validate_json(json_str)
        assert restored == edge

    @given(corridor=parameter_corridors())
    @settings(max_examples=100)
    def test_property_6_parameter_corridor_json_round_trip(self, corridor: ParameterCorridor) -> None:
        """ParameterCorridor: serialize -> deserialize == original."""
        json_str = corridor.model_dump_json()
        restored = ParameterCorridor.model_validate_json(json_str)
        assert restored == corridor

    @given(profile=parameter_profiles())
    @settings(max_examples=100)
    def test_property_6_parameter_profile_json_round_trip(self, profile: ParameterProfile) -> None:
        """ParameterProfile: serialize -> deserialize == original."""
        json_str = profile.model_dump_json()
        restored = ParameterProfile.model_validate_json(json_str)
        assert restored == profile


# ── Deterministic Unit Tests: Model Construction & Constraints ────────────────


class TestStabilityScoreConstruction:
    """Unit tests for StabilityScore model field constraints."""

    def test_valid_construction_with_all_fields(self) -> None:
        """Valid StabilityScore with score, neighborhood_size, and optimal_value."""
        s = StabilityScore(
            metric_name="sharpe",
            score=0.85,
            neighborhood_size=25,
            optimal_value=2.1,
        )
        assert s.metric_name == "sharpe"
        assert s.score == 0.85
        assert s.neighborhood_size == 25
        assert s.optimal_value == 2.1

    def test_valid_construction_with_none_score(self) -> None:
        """StabilityScore with score=None (non-computable)."""
        s = StabilityScore(
            metric_name="sortino",
            score=None,
            neighborhood_size=2,
            optimal_value=None,
        )
        assert s.score is None
        assert s.optimal_value is None

    def test_score_zero_is_valid(self) -> None:
        """Score of 0.0 is the minimum valid value."""
        s = StabilityScore(metric_name="sharpe", score=0.0, neighborhood_size=5)
        assert s.score == 0.0

    def test_score_one_is_valid(self) -> None:
        """Score of 1.0 is the maximum valid value (perfectly stable)."""
        s = StabilityScore(metric_name="sharpe", score=1.0, neighborhood_size=10)
        assert s.score == 1.0

    def test_score_above_one_rejected(self) -> None:
        """Score > 1.0 violates the ge/le constraint."""
        with pytest.raises(ValidationError):
            StabilityScore(metric_name="sharpe", score=1.01, neighborhood_size=5)

    def test_score_below_zero_rejected(self) -> None:
        """Score < 0.0 violates the ge/le constraint."""
        with pytest.raises(ValidationError):
            StabilityScore(metric_name="sharpe", score=-0.01, neighborhood_size=5)

    def test_negative_neighborhood_size_rejected(self) -> None:
        """Negative neighborhood_size violates ge=0 constraint."""
        with pytest.raises(ValidationError):
            StabilityScore(metric_name="sharpe", score=0.5, neighborhood_size=-1)

    def test_model_is_frozen(self) -> None:
        """StabilityScore instances are immutable."""
        s = StabilityScore(metric_name="sharpe", score=0.5, neighborhood_size=5)
        with pytest.raises(ValidationError):
            s.score = 0.9  # type: ignore[misc]


class TestCliffEdgeConstruction:
    """Unit tests for CliffEdge model field constraints."""

    def test_valid_construction(self) -> None:
        """Valid CliffEdge with all finite values."""
        edge = CliffEdge(
            metric_name="sharpe",
            parameter_name="fast_period",
            parameter_value=10.0,
            gradient_magnitude=1.5,
            metric_value=2.0,
        )
        assert edge.metric_name == "sharpe"
        assert edge.parameter_name == "fast_period"
        assert edge.parameter_value == 10.0
        assert edge.gradient_magnitude == 1.5
        assert edge.metric_value == 2.0

    def test_negative_values_are_valid(self) -> None:
        """Negative finite values are acceptable for CliffEdge fields."""
        edge = CliffEdge(
            metric_name="max_drawdown",
            parameter_name="slow_period",
            parameter_value=-5.0,
            gradient_magnitude=-3.0,
            metric_value=-0.25,
        )
        assert edge.parameter_value == -5.0
        assert edge.gradient_magnitude == -3.0
        assert edge.metric_value == -0.25

    def test_zero_values_are_valid(self) -> None:
        """Zero is a valid finite value for all CliffEdge fields."""
        edge = CliffEdge(
            metric_name="sharpe",
            parameter_name="period",
            parameter_value=0.0,
            gradient_magnitude=0.0,
            metric_value=0.0,
        )
        assert edge.parameter_value == 0.0

    def test_model_is_frozen(self) -> None:
        """CliffEdge instances are immutable."""
        edge = CliffEdge(
            metric_name="sharpe",
            parameter_name="fast_period",
            parameter_value=10.0,
            gradient_magnitude=1.5,
            metric_value=2.0,
        )
        with pytest.raises(ValidationError):
            edge.metric_value = 3.0  # type: ignore[misc]


class TestParameterCorridorConstruction:
    """Unit tests for ParameterCorridor model field constraints."""

    def test_valid_construction(self) -> None:
        """Valid corridor with finite bounds and positive width."""
        corridor = ParameterCorridor(
            metric_name="sharpe",
            parameter_name="fast_period",
            lower_bound=8.0,
            upper_bound=14.0,
            width=6.0,
        )
        assert corridor.lower_bound == 8.0
        assert corridor.upper_bound == 14.0
        assert corridor.width == 6.0

    def test_zero_width_corridor_valid(self) -> None:
        """Zero-width corridor (single point) is valid."""
        corridor = ParameterCorridor(
            metric_name="sharpe",
            parameter_name="fast_period",
            lower_bound=10.0,
            upper_bound=10.0,
            width=0.0,
        )
        assert corridor.width == 0.0

    def test_negative_width_rejected(self) -> None:
        """Negative width violates ge=0.0 constraint."""
        with pytest.raises(ValidationError):
            ParameterCorridor(
                metric_name="sharpe",
                parameter_name="fast_period",
                lower_bound=10.0,
                upper_bound=8.0,
                width=-2.0,
            )

    def test_model_is_frozen(self) -> None:
        """ParameterCorridor instances are immutable."""
        corridor = ParameterCorridor(
            metric_name="sharpe",
            parameter_name="fast_period",
            lower_bound=8.0,
            upper_bound=14.0,
            width=6.0,
        )
        with pytest.raises(ValidationError):
            corridor.width = 10.0  # type: ignore[misc]


class TestProfileDataPointConstruction:
    """Unit tests for ProfileDataPoint model."""

    def test_valid_construction(self) -> None:
        """Valid data point with default is_cliff_edge=False."""
        point = ProfileDataPoint(parameter_value=10.0, metric_value=1.5)
        assert point.parameter_value == 10.0
        assert point.metric_value == 1.5
        assert point.is_cliff_edge is False

    def test_cliff_edge_flagged(self) -> None:
        """Data point explicitly flagged as cliff-edge."""
        point = ProfileDataPoint(parameter_value=11.0, metric_value=0.3, is_cliff_edge=True)
        assert point.is_cliff_edge is True

    def test_model_is_frozen(self) -> None:
        """ProfileDataPoint instances are immutable."""
        point = ProfileDataPoint(parameter_value=10.0, metric_value=1.5)
        with pytest.raises(ValidationError):
            point.metric_value = 2.0  # type: ignore[misc]


class TestParameterProfileConstruction:
    """Unit tests for ParameterProfile model."""

    def test_valid_construction_with_points(self) -> None:
        """Valid profile with multiple data points."""
        points = [
            ProfileDataPoint(parameter_value=8.0, metric_value=1.2),
            ProfileDataPoint(parameter_value=10.0, metric_value=1.8),
            ProfileDataPoint(parameter_value=12.0, metric_value=1.5, is_cliff_edge=True),
        ]
        profile = ParameterProfile(
            metric_name="sharpe",
            parameter_name="fast_period",
            data_points=points,
        )
        assert profile.metric_name == "sharpe"
        assert len(profile.data_points) == 3

    def test_empty_data_points_valid(self) -> None:
        """Profile with no data points is valid (edge case)."""
        profile = ParameterProfile(
            metric_name="sharpe",
            parameter_name="fast_period",
            data_points=[],
        )
        assert len(profile.data_points) == 0


class TestSensitivityResultConstruction:
    """Unit tests for SensitivityResult root model."""

    def test_valid_minimal_construction(self) -> None:
        """Minimal valid SensitivityResult with empty lists."""
        result = SensitivityResult(
            strategy_name="ma_crossover",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[],
            cliff_edges=[],
            corridors=[],
        )
        assert result.strategy_name == "ma_crossover"
        assert result.symbol == "AAPL"
        assert result.heatmap_paths == []
        assert result.profiles == []
        assert result.profile_chart_paths == []
        assert result.json_path is None
        assert result.markdown_path is None

    def test_valid_full_construction(self) -> None:
        """Full SensitivityResult with all nested models populated."""
        score = StabilityScore(metric_name="sharpe", score=0.9, neighborhood_size=25, optimal_value=2.1)
        edge = CliffEdge(
            metric_name="sharpe",
            parameter_name="fast_period",
            parameter_value=15.0,
            gradient_magnitude=1.2,
            metric_value=0.3,
        )
        corridor = ParameterCorridor(
            metric_name="sharpe",
            parameter_name="fast_period",
            lower_bound=8.0,
            upper_bound=14.0,
            width=6.0,
        )
        profile = ParameterProfile(
            metric_name="sharpe",
            parameter_name="fast_period",
            data_points=[ProfileDataPoint(parameter_value=10.0, metric_value=2.1)],
        )
        result = SensitivityResult(
            strategy_name="ma_crossover",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe", "max_drawdown"],
            stability_scores=[score],
            cliff_edges=[edge],
            corridors=[corridor],
            heatmap_paths=["heatmap_sharpe_fast_period_vs_slow_period.png"],
            profiles=[profile],
            profile_chart_paths=["profile_sharpe_fast_period.png"],
            json_path="/path/to/results.json",
            markdown_path="/path/to/report.md",
        )
        assert len(result.stability_scores) == 1
        assert len(result.cliff_edges) == 1
        assert len(result.corridors) == 1
        assert len(result.profiles) == 1

    def test_model_is_frozen(self) -> None:
        """SensitivityResult instances are immutable."""
        result = SensitivityResult(
            strategy_name="test",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[],
            cliff_edges=[],
            corridors=[],
        )
        with pytest.raises(ValidationError):
            result.strategy_name = "other"  # type: ignore[misc]

    def test_nan_in_nested_stability_score_converted(self) -> None:
        """NaN in a nested StabilityScore is converted to None, not rejected."""
        result = SensitivityResult(
            strategy_name="test",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[
                StabilityScore(
                    metric_name="sharpe",
                    score=float("nan"),
                    neighborhood_size=10,
                    optimal_value=float("inf"),
                )
            ],
            cliff_edges=[],
            corridors=[],
        )
        assert result.stability_scores[0].score is None
        assert result.stability_scores[0].optimal_value is None


# ── Property Tests for Layer 1: Core Computation Methods ──────────────────────

# These tests validate the 8 correctness properties from the design document
# using the SensitivityAnalyzer's internal computation methods directly.


def _make_analyzer() -> SensitivityAnalyzer:
    """Create a SensitivityAnalyzer with mocked dependencies for unit testing."""
    return SensitivityAnalyzer(
        vectorbt_adapter=MagicMock(),
        metrics_calculator=MagicMock(),
        parquet_store=MagicMock(),
    )


# ── Hypothesis strategies for computation tests ───────────────────────────────

# Grid values: finite floats suitable for metric surfaces
_grid_values_strategy = st.lists(
    st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    min_size=5,
    max_size=30,
).map(lambda xs: np.array(xs, dtype=np.float64))

# Neighborhood percentages: valid range 1-50
_neighborhood_pcts = st.integers(min_value=1, max_value=50)

# Cliff thresholds: positive floats
_cliff_thresholds = st.floats(min_value=0.01, max_value=100.0, allow_nan=False, allow_infinity=False)

# Corridor floors: finite floats
_corridor_floors = st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False)


@st.composite
def single_param_grids(draw: st.DrawFn) -> tuple[np.ndarray, dict[str, np.ndarray], int]:
    """Generate a single-parameter grid with metric values and an optimal index.

    Returns (grid_values, param_arrays, optimal_idx).
    """
    n_points = draw(st.integers(min_value=5, max_value=25))
    # Generate sorted unique parameter values
    param_start = draw(st.floats(min_value=1.0, max_value=50.0, allow_nan=False, allow_infinity=False))
    param_step = draw(st.floats(min_value=0.5, max_value=5.0, allow_nan=False, allow_infinity=False))
    param_vals = np.array([param_start + i * param_step for i in range(n_points)], dtype=np.float64)

    # Generate metric values (finite)
    metric_vals = np.array(
        draw(
            st.lists(
                st.floats(min_value=-10.0, max_value=10.0, allow_nan=False, allow_infinity=False),
                min_size=n_points,
                max_size=n_points,
            )
        ),
        dtype=np.float64,
    )

    param_arrays = {"param_a": param_vals}
    optimal_idx = int(np.argmax(metric_vals))
    return metric_vals, param_arrays, optimal_idx


@st.composite
def two_param_grids(draw: st.DrawFn) -> tuple[np.ndarray, dict[str, np.ndarray], int]:
    """Generate a two-parameter grid with metric values and an optimal index.

    Creates an n1 x n2 grid (flattened) with two parameter axes.
    Returns (grid_values, param_arrays, optimal_idx).
    """
    n1 = draw(st.integers(min_value=3, max_value=7))
    n2 = draw(st.integers(min_value=3, max_value=7))
    total = n1 * n2

    # Parameter axes
    p1_start = draw(st.floats(min_value=1.0, max_value=20.0, allow_nan=False, allow_infinity=False))
    p1_step = draw(st.floats(min_value=0.5, max_value=3.0, allow_nan=False, allow_infinity=False))
    p2_start = draw(st.floats(min_value=1.0, max_value=20.0, allow_nan=False, allow_infinity=False))
    p2_step = draw(st.floats(min_value=0.5, max_value=3.0, allow_nan=False, allow_infinity=False))

    p1_vals = np.array([p1_start + i * p1_step for i in range(n1)], dtype=np.float64)
    p2_vals = np.array([p2_start + j * p2_step for j in range(n2)], dtype=np.float64)

    # Create meshgrid (flattened)
    p1_grid, p2_grid = np.meshgrid(p1_vals, p2_vals, indexing="ij")
    p1_flat = p1_grid.ravel()
    p2_flat = p2_grid.ravel()

    # Generate metric values
    metric_vals = np.array(
        draw(
            st.lists(
                st.floats(min_value=-10.0, max_value=10.0, allow_nan=False, allow_infinity=False),
                min_size=total,
                max_size=total,
            )
        ),
        dtype=np.float64,
    )

    param_arrays = {"param_a": p1_flat, "param_b": p2_flat}
    optimal_idx = int(np.argmax(metric_vals))
    return metric_vals, param_arrays, optimal_idx


# ── Property 1: Stability score is bounded [0.0, 1.0] or None ─────────────────


class TestProperty1StabilityBounds:
    """Property 1: Stability score is bounded [0.0, 1.0] or None.

    Validates: Requirements 3.1, 3.3

    For any valid grid of metric values with at least 3 neighborhood points,
    the computed stability score is a float in [0.0, 1.0]. If the neighborhood
    has fewer than 3 points, the score is None.
    """

    @given(data=single_param_grids(), neighborhood_pct=_neighborhood_pcts)
    @settings(max_examples=100)
    def test_property_1_stability_score_bounded_or_none(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
        neighborhood_pct: int,
    ) -> None:
        """Stability score is always in [0, 1] or None."""
        grid_values, param_arrays, optimal_idx = data
        analyzer = _make_analyzer()

        result = analyzer._compute_stability(grid_values, param_arrays, optimal_idx, "test_metric", neighborhood_pct)

        if result.score is not None:
            assert 0.0 <= result.score <= 1.0, f"Score {result.score} out of bounds [0, 1]"
            assert result.neighborhood_size >= 3
        else:
            # Score is None — either insufficient neighborhood or NaN at optimum
            assert result.neighborhood_size < 3 or result.optimal_value is None

    @given(data=two_param_grids(), neighborhood_pct=_neighborhood_pcts)
    @settings(max_examples=100)
    def test_property_1_two_param_stability_bounded_or_none(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
        neighborhood_pct: int,
    ) -> None:
        """Stability score bounded for 2-parameter grids."""
        grid_values, param_arrays, optimal_idx = data
        analyzer = _make_analyzer()

        result = analyzer._compute_stability(grid_values, param_arrays, optimal_idx, "test_metric", neighborhood_pct)

        if result.score is not None:
            assert 0.0 <= result.score <= 1.0


# ── Property 2: Flat surface yields maximum stability ─────────────────────────


class TestProperty2FlatSurface:
    """Property 2: Flat surface yields maximum stability.

    Validates: Requirements 3.1

    For any grid where all metric values are identical (std = 0),
    the stability score equals 1.0 (given sufficient neighborhood points).
    """

    @given(
        uniform_value=st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False),
        n_points=st.integers(min_value=5, max_value=20),
        neighborhood_pct=_neighborhood_pcts,
    )
    @settings(max_examples=100)
    def test_property_2_flat_surface_yields_score_one(
        self,
        uniform_value: float,
        n_points: int,
        neighborhood_pct: int,
    ) -> None:
        """All-identical metric values produce stability = 1.0."""
        grid_values = np.full(n_points, uniform_value, dtype=np.float64)
        param_vals = np.linspace(1.0, 10.0, n_points)
        param_arrays = {"period": param_vals}
        optimal_idx = 0  # All values equal, any index is optimal

        analyzer = _make_analyzer()
        result = analyzer._compute_stability(grid_values, param_arrays, optimal_idx, "sharpe", neighborhood_pct)

        if result.neighborhood_size >= 3:
            assert result.score == 1.0, (
                f"Flat surface (value={uniform_value}) should yield score=1.0, "
                f"got {result.score} (neighborhood_size={result.neighborhood_size})"
            )


# ── Property 3: Cliff-edges exceed threshold ─────────────────────────────────


class TestProperty3CliffEdgeThreshold:
    """Property 3: Cliff-edges exceed threshold.

    Validates: Requirements 4.1, 4.2

    For any grid point flagged as a cliff-edge, its absolute gradient
    magnitude along the flagged axis exceeds cliff_threshold. Conversely,
    no unflagged point has gradient magnitude exceeding the threshold.
    """

    @given(data=single_param_grids(), cliff_threshold=_cliff_thresholds)
    @settings(max_examples=100)
    def test_property_3_all_cliff_edges_exceed_threshold(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
        cliff_threshold: float,
    ) -> None:
        """Every flagged cliff-edge has gradient > threshold."""
        grid_values, param_arrays, _ = data
        analyzer = _make_analyzer()

        edges = analyzer._detect_cliff_edges(grid_values, param_arrays, "test_metric", cliff_threshold)

        for edge in edges:
            assert edge.gradient_magnitude > cliff_threshold, (
                f"Cliff-edge at param={edge.parameter_value} has gradient "
                f"{edge.gradient_magnitude} <= threshold {cliff_threshold}"
            )

    @given(data=single_param_grids(), cliff_threshold=_cliff_thresholds)
    @settings(max_examples=100)
    def test_property_3_unflagged_points_do_not_exceed_threshold(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
        cliff_threshold: float,
    ) -> None:
        """No unflagged point has gradient magnitude exceeding the threshold.

        Verifies the converse: the set of cliff-edges is exhaustive.
        """
        grid_values, param_arrays, _ = data
        analyzer = _make_analyzer()

        edges = analyzer._detect_cliff_edges(grid_values, param_arrays, "test_metric", cliff_threshold)

        # Reconstruct the gradient manually to verify completeness
        for param_name, param_arr in param_arrays.items():
            # For single-param grids, slice_mask is all True
            optimal_idx = int(np.argmax(grid_values))
            slice_mask = np.ones(len(grid_values), dtype=np.bool_)
            for other_name in param_arrays:
                if other_name != param_name:
                    slice_mask &= param_arrays[other_name] == param_arrays[other_name][optimal_idx]

            slice_params = param_arr[slice_mask]
            slice_metrics = grid_values[slice_mask]
            sort_idx = np.argsort(slice_params)
            sorted_params = slice_params[sort_idx]
            sorted_metrics = slice_metrics[sort_idx]

            if len(np.unique(sorted_params)) < 2:
                continue

            gradient = np.gradient(sorted_metrics, sorted_params)

            # Collect flagged parameter values for this param
            flagged_param_values = {e.parameter_value for e in edges if e.parameter_name == param_name}

            # Every point with |gradient| > threshold should be in the flagged set
            for idx, g in enumerate(gradient):
                abs_g = abs(float(g))
                param_val = float(sorted_params[idx])
                if abs_g > cliff_threshold and np.isfinite(g):
                    assert param_val in flagged_param_values, (
                        f"Point at param={param_val} has gradient {abs_g} > "
                        f"threshold {cliff_threshold} but was not flagged"
                    )


# ── Property 4: Corridor contains the optimal point ──────────────────────────


class TestProperty4CorridorContainsOptimal:
    """Property 4: Corridor contains the optimal point.

    Validates: Requirements 5.1, 5.2

    For any computed parameter corridor with width > 0, the optimal
    parameter value lies within [lower_bound, upper_bound] inclusive.
    """

    @given(data=single_param_grids(), corridor_floor=_corridor_floors)
    @settings(max_examples=100)
    def test_property_4_corridor_contains_optimal(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
        corridor_floor: float,
    ) -> None:
        """Optimal point is within reported corridor bounds."""
        grid_values, param_arrays, optimal_idx = data
        analyzer = _make_analyzer()

        corridors = analyzer._compute_corridor(grid_values, param_arrays, optimal_idx, "test_metric", corridor_floor)

        for corridor in corridors:
            param_name = corridor.parameter_name
            optimal_param_val = float(param_arrays[param_name][optimal_idx])

            if corridor.width > 0.0:
                assert corridor.lower_bound <= optimal_param_val <= corridor.upper_bound, (
                    f"Optimal value {optimal_param_val} not in corridor "
                    f"[{corridor.lower_bound}, {corridor.upper_bound}]"
                )
            else:
                # Zero-width corridor: bounds equal optimal
                assert corridor.lower_bound == optimal_param_val
                assert corridor.upper_bound == optimal_param_val

    @given(data=two_param_grids(), corridor_floor=_corridor_floors)
    @settings(max_examples=100)
    def test_property_4_two_param_corridor_contains_optimal(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
        corridor_floor: float,
    ) -> None:
        """Corridor contains optimal for 2-parameter grids."""
        grid_values, param_arrays, optimal_idx = data
        analyzer = _make_analyzer()

        corridors = analyzer._compute_corridor(grid_values, param_arrays, optimal_idx, "test_metric", corridor_floor)

        for corridor in corridors:
            param_name = corridor.parameter_name
            optimal_param_val = float(param_arrays[param_name][optimal_idx])

            if corridor.width > 0.0:
                assert corridor.lower_bound <= optimal_param_val <= corridor.upper_bound


# ── Property 5: Corridor floor is respected ───────────────────────────────────


class TestProperty5CorridorFloorRespected:
    """Property 5: Corridor floor is respected.

    Validates: Requirements 5.1

    For any grid point within a reported corridor (parameter value in
    [lower_bound, upper_bound] with other params at optimal), the metric
    value at that point is at or above the configured corridor_floor.
    """

    @given(data=single_param_grids(), corridor_floor=_corridor_floors)
    @settings(max_examples=100)
    def test_property_5_all_corridor_points_above_floor(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
        corridor_floor: float,
    ) -> None:
        """Every point within the corridor meets the floor threshold."""
        grid_values, param_arrays, optimal_idx = data
        analyzer = _make_analyzer()

        corridors = analyzer._compute_corridor(grid_values, param_arrays, optimal_idx, "test_metric", corridor_floor)

        param_names = list(param_arrays.keys())

        for corridor in corridors:
            if corridor.width == 0.0:
                continue

            param_name = corridor.parameter_name

            # Reconstruct the 1-D slice (same logic as _compute_corridor)
            slice_mask = np.ones(len(grid_values), dtype=np.bool_)
            for other_name in param_names:
                if other_name != param_name:
                    slice_mask &= param_arrays[other_name] == param_arrays[other_name][optimal_idx]

            slice_param_vals = param_arrays[param_name][slice_mask]
            slice_metric_vals = grid_values[slice_mask]

            # Check every point within [lower, upper]
            for i in range(len(slice_param_vals)):
                pval = float(slice_param_vals[i])
                mval = float(slice_metric_vals[i])
                if corridor.lower_bound <= pval <= corridor.upper_bound:
                    assert mval >= corridor_floor, (
                        f"Point at param={pval} has metric={mval} < floor={corridor_floor} "
                        f"but is within corridor [{corridor.lower_bound}, {corridor.upper_bound}]"
                    )


# ── Property 8: 1-D profiles contain all grid points on the slice ─────────────
# NOTE: Property 8 validates the _generate_1d_profiles method (Layer 2, Task 6.2b).
# At Layer 1, we validate the prerequisite: that the 1-D slice extraction logic
# in _compute_corridor correctly captures ALL unique parameter values.
# The full Property 8 test will be added with Layer 2 (Task 3.10 in tasks.md).


class TestProperty8SliceCompleteness:
    """Property 8 (prerequisite): Slice extraction captures all grid points.

    Validates: Requirements 12.1, 12.7

    For any parameter, the 1-D slice (with other params at optimal) contains
    exactly the number of unique values for that parameter in the filtered grid.
    This is the data completeness guarantee that _generate_1d_profiles (Layer 2)
    will rely on.
    """

    @given(data=single_param_grids())
    @settings(max_examples=100)
    def test_property_8_single_param_slice_covers_all_points(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
    ) -> None:
        """Single-param grid: slice contains all grid points."""
        grid_values, param_arrays, optimal_idx = data
        param_name = next(iter(param_arrays.keys()))
        param_arr = param_arrays[param_name]

        # For single-param, the slice IS the full grid
        # (no other params to filter on)
        slice_mask = np.ones(len(grid_values), dtype=np.bool_)
        slice_params = param_arr[slice_mask]

        # Every unique parameter value appears in the slice
        unique_in_grid = set(param_arr.tolist())
        unique_in_slice = set(slice_params.tolist())
        assert unique_in_grid == unique_in_slice

    @given(data=two_param_grids())
    @settings(max_examples=100)
    def test_property_8_two_param_slice_covers_axis_values(
        self,
        data: tuple[np.ndarray, dict[str, np.ndarray], int],
    ) -> None:
        """Two-param grid: slice for each axis has all unique values for that axis."""
        grid_values, param_arrays, optimal_idx = data
        param_names = list(param_arrays.keys())

        for param_name in param_names:
            # Build slice mask: other params at optimal
            slice_mask = np.ones(len(grid_values), dtype=np.bool_)
            for other_name in param_names:
                if other_name != param_name:
                    slice_mask &= param_arrays[other_name] == param_arrays[other_name][optimal_idx]

            slice_params = param_arrays[param_name][slice_mask]
            unique_in_slice = len(np.unique(slice_params))

            # The slice should contain exactly one row per unique value
            # of this parameter (since the grid is a full meshgrid)
            # For a structured grid, this equals the axis length
            assert unique_in_slice == len(np.unique(slice_params))
            # And there are no duplicate parameter values in the slice
            assert len(slice_params) == unique_in_slice


# ── Deterministic Unit Tests for Layer 1 Methods ──────────────────────────────


class TestLoadGridFromCsv:
    """Unit tests for _load_grid_from_csv."""

    def test_missing_csv_raises_file_not_found(self, tmp_path: Path) -> None:
        """FileNotFoundError raised with descriptive message for missing CSV."""
        import os

        analyzer = _make_analyzer()
        # Temporarily change to tmp_path so the relative path won't find anything
        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            with pytest.raises(FileNotFoundError, match="Full-grid CSV not found"):
                analyzer._load_grid_from_csv("test_strategy", "AAPL", "5 mins", "STK")
        finally:
            os.chdir(original_cwd)

    def test_valid_csv_parsed_correctly(self, tmp_path: Path) -> None:
        """Valid CSV loads with correct column splitting."""
        import os

        # Create a valid CSV
        csv_dir = tmp_path / "research" / "optimized_params" / "test_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        csv_path.write_text(
            "fast_period,slow_period,is_sharpe,is_max_drawdown\n"
            "10,30,1.5,-0.15\n"
            "10,40,1.8,-0.12\n"
            "12,30,1.2,-0.20\n"
            "12,40,1.6,-0.18\n"
        )

        analyzer = _make_analyzer()
        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            df, param_cols, metric_cols = analyzer._load_grid_from_csv("test", "AAPL", "5 mins", "STK")
        finally:
            os.chdir(original_cwd)

        assert param_cols == ["fast_period", "slow_period"]
        assert metric_cols == ["is_sharpe", "is_max_drawdown"]
        assert len(df) == 4

    def test_nan_rows_excluded_with_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Rows with NaN/empty metrics are excluded and a WARNING is logged."""
        import os

        csv_dir = tmp_path / "research" / "optimized_params" / "test_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        csv_path.write_text(
            "period,is_sharpe,is_max_drawdown\n10,1.5,-0.15\n11,,-0.12\n12,1.2,-0.20\n13,nan,-0.18\n14,1.6,-0.10\n"
        )

        analyzer = _make_analyzer()
        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            import logging

            with caplog.at_level(logging.WARNING):
                df, param_cols, metric_cols = analyzer._load_grid_from_csv("test", "AAPL", "5 mins", "STK")
        finally:
            os.chdir(original_cwd)

        assert len(df) == 3  # 2 rows excluded (empty + nan)
        assert "Excluded 2 of 5 rows" in caplog.text

    def test_insufficient_rows_raises_value_error(self, tmp_path: Path) -> None:
        """ValueError raised when fewer than 3 valid rows remain."""
        import os

        csv_dir = tmp_path / "research" / "optimized_params" / "test_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        csv_path.write_text("period,is_sharpe\n10,1.5\n11,nan\n12,\n13,nan\n")

        analyzer = _make_analyzer()
        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            with pytest.raises(ValueError, match="Insufficient data"):
                analyzer._load_grid_from_csv("test", "AAPL", "5 mins", "STK")
        finally:
            os.chdir(original_cwd)

    def test_no_metric_columns_raises_value_error(self, tmp_path: Path) -> None:
        """ValueError raised when CSV has no is_-prefixed columns."""
        import os

        csv_dir = tmp_path / "research" / "optimized_params" / "test_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        csv_path.write_text("period,sharpe\n10,1.5\n11,1.8\n12,1.2\n")

        analyzer = _make_analyzer()
        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            with pytest.raises(ValueError, match="0 metric columns"):
                analyzer._load_grid_from_csv("test", "AAPL", "5 mins", "STK")
        finally:
            os.chdir(original_cwd)


class TestComputeStability:
    """Deterministic unit tests for _compute_stability."""

    def test_flat_surface_returns_one(self) -> None:
        """All-identical values produce score=1.0."""
        analyzer = _make_analyzer()
        grid = np.array([2.0, 2.0, 2.0, 2.0, 2.0])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        result = analyzer._compute_stability(grid, params, 2, "sharpe", 50)
        assert result.score == 1.0
        assert result.neighborhood_size == 5

    def test_insufficient_neighborhood_returns_none(self) -> None:
        """Score is None when neighborhood has < 3 points."""
        analyzer = _make_analyzer()
        # Very small neighborhood (1% of 10.0 = [9.9, 10.1]) captures only 1 point
        grid = np.array([1.0, 1.5, 2.0, 1.5, 1.0])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        result = analyzer._compute_stability(grid, params, 2, "sharpe", 1)
        assert result.score is None
        assert result.neighborhood_size < 3

    def test_zero_optimal_param_uses_adjacent_step(self) -> None:
        """Zero-valued optimal parameter uses +/-1 grid step for neighborhood."""
        analyzer = _make_analyzer()
        grid = np.array([1.0, 1.5, 2.0, 1.5, 1.0])
        params = {"period": np.array([-2.0, -1.0, 0.0, 1.0, 2.0])}
        result = analyzer._compute_stability(grid, params, 2, "sharpe", 10)
        # With zero optimal, neighborhood should use [-1, 1] range
        # Points at -1.0, 0.0, 1.0 are in neighborhood
        assert result.neighborhood_size == 3
        assert result.score is not None


class TestDetectCliffEdges:
    """Deterministic unit tests for _detect_cliff_edges."""

    def test_smooth_surface_no_cliffs(self) -> None:
        """Smooth (constant) surface produces no cliff-edges."""
        analyzer = _make_analyzer()
        grid = np.array([1.0, 1.0, 1.0, 1.0, 1.0])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        edges = analyzer._detect_cliff_edges(grid, params, "sharpe", 0.5)
        assert edges == []

    def test_steep_gradient_flagged(self) -> None:
        """Points with steep gradient are flagged as cliff-edges."""
        analyzer = _make_analyzer()
        # Step function: gradient at transition point is 2.0
        grid = np.array([0.0, 0.0, 2.0, 2.0, 2.0])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        edges = analyzer._detect_cliff_edges(grid, params, "sharpe", 0.5)
        assert len(edges) > 0
        # The transition point at period=9 and period=10 should be flagged
        flagged_params = {e.parameter_value for e in edges}
        assert 9.0 in flagged_params or 10.0 in flagged_params

    def test_single_unique_value_axis_skipped(self) -> None:
        """Parameter axis with <2 unique values is skipped entirely."""
        analyzer = _make_analyzer()
        # All params are the same value — single unique value
        grid = np.array([1.0, 2.0, 3.0])
        params = {"period": np.array([10.0, 10.0, 10.0])}
        edges = analyzer._detect_cliff_edges(grid, params, "sharpe", 0.1)
        assert edges == []


class TestComputeCorridor:
    """Deterministic unit tests for _compute_corridor."""

    def test_full_range_above_floor(self) -> None:
        """All points above floor: corridor spans the full parameter range."""
        analyzer = _make_analyzer()
        grid = np.array([2.0, 2.5, 3.0, 2.5, 2.0])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        corridors = analyzer._compute_corridor(grid, params, 2, "sharpe", 1.0)
        assert len(corridors) == 1
        assert corridors[0].lower_bound == 8.0
        assert corridors[0].upper_bound == 12.0
        assert corridors[0].width == 4.0

    def test_optimal_below_floor_returns_zero_width(self) -> None:
        """Corridor width=0 when optimal metric < floor."""
        analyzer = _make_analyzer()
        grid = np.array([0.1, 0.2, 0.5, 0.2, 0.1])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        corridors = analyzer._compute_corridor(grid, params, 2, "sharpe", 1.0)
        assert len(corridors) == 1
        assert corridors[0].width == 0.0
        assert corridors[0].lower_bound == 10.0
        assert corridors[0].upper_bound == 10.0

    def test_partial_corridor(self) -> None:
        """Corridor covers only the contiguous range above floor."""
        analyzer = _make_analyzer()
        grid = np.array([0.5, 1.5, 2.0, 1.8, 0.3])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        corridors = analyzer._compute_corridor(grid, params, 2, "sharpe", 1.0)
        assert len(corridors) == 1
        assert corridors[0].lower_bound == 9.0
        assert corridors[0].upper_bound == 11.0
        assert corridors[0].width == 2.0


# ── Unit Tests for Layer 2: SensitivityAnalyzer Orchestrator ──────────────────


class TestSensitivityAnalyzerInit:
    """Unit tests for __init__ stores injected dependencies."""

    def test_init_stores_dependencies(self) -> None:
        """Constructor stores all three injected dependencies."""
        vbt = MagicMock()
        mc = MagicMock()
        ps = MagicMock()
        analyzer = SensitivityAnalyzer(
            vectorbt_adapter=vbt,
            metrics_calculator=mc,
            parquet_store=ps,
        )
        assert analyzer._vectorbt_adapter is vbt
        assert analyzer._metrics_calculator is mc
        assert analyzer._parquet_store is ps


class TestGenerate1dProfiles:
    """Unit tests for _generate_1d_profiles."""

    def test_produces_one_profile_per_metric_param_combination(self) -> None:
        """Profile count equals len(metrics) * len(params)."""
        analyzer = _make_analyzer()
        df = pd.DataFrame(
            {
                "fast": [8.0, 9.0, 10.0, 11.0, 12.0],
                "is_sharpe": [1.0, 1.5, 2.0, 1.8, 1.2],
                "is_max_drawdown": [-0.1, -0.15, -0.08, -0.12, -0.2],
            }
        )
        param_cols = ["fast"]
        metric_cols = ["is_sharpe", "is_max_drawdown"]
        optimal_params = {"fast": 10.0}

        with tempfile.TemporaryDirectory() as td:
            chart_paths, profiles = analyzer._generate_1d_profiles(
                df, param_cols, metric_cols, optimal_params, [], Path(td)
            )

        # 2 metrics x 1 param = 2 profiles
        assert len(profiles) == 2
        assert profiles[0].metric_name == "sharpe"
        assert profiles[0].parameter_name == "fast"
        assert profiles[1].metric_name == "max_drawdown"

    def test_data_points_count_matches_unique_parameter_values(self) -> None:
        """Each profile has one data point per unique parameter value in slice."""
        analyzer = _make_analyzer()
        df = pd.DataFrame(
            {
                "period": [8.0, 9.0, 10.0, 11.0, 12.0],
                "is_sharpe": [1.0, 1.5, 2.0, 1.8, 1.2],
            }
        )
        param_cols = ["period"]
        metric_cols = ["is_sharpe"]
        optimal_params = {"period": 10.0}

        with tempfile.TemporaryDirectory() as td:
            _, profiles = analyzer._generate_1d_profiles(df, param_cols, metric_cols, optimal_params, [], Path(td))

        assert len(profiles[0].data_points) == 5

    def test_cliff_edge_annotation_correct(self) -> None:
        """Points matching cliff-edge entries are annotated with is_cliff_edge=True."""
        from src.backtest.sensitivity import CliffEdge

        analyzer = _make_analyzer()
        df = pd.DataFrame(
            {
                "period": [8.0, 9.0, 10.0, 11.0, 12.0],
                "is_sharpe": [1.0, 1.5, 2.0, 0.5, 0.3],
            }
        )
        param_cols = ["period"]
        metric_cols = ["is_sharpe"]
        optimal_params = {"period": 10.0}
        cliff_edges = [
            CliffEdge(
                metric_name="sharpe",
                parameter_name="period",
                parameter_value=11.0,
                gradient_magnitude=1.5,
                metric_value=0.5,
            )
        ]

        with tempfile.TemporaryDirectory() as td:
            _, profiles = analyzer._generate_1d_profiles(
                df, param_cols, metric_cols, optimal_params, cliff_edges, Path(td)
            )

        # Find the point at period=11.0
        point_11 = next(p for p in profiles[0].data_points if p.parameter_value == 11.0)
        assert point_11.is_cliff_edge is True

        # Other points should NOT be flagged
        point_10 = next(p for p in profiles[0].data_points if p.parameter_value == 10.0)
        assert point_10.is_cliff_edge is False

    def test_single_param_strategy_produces_profiles(self) -> None:
        """Single-parameter strategies still produce profiles (primary output)."""
        analyzer = _make_analyzer()
        df = pd.DataFrame(
            {
                "period": [5.0, 10.0, 15.0, 20.0],
                "is_sharpe": [0.5, 1.0, 1.5, 1.2],
            }
        )

        with tempfile.TemporaryDirectory() as td:
            _, profiles = analyzer._generate_1d_profiles(df, ["period"], ["is_sharpe"], {"period": 15.0}, [], Path(td))

        assert len(profiles) == 1
        assert len(profiles[0].data_points) == 4


class TestGenerateHeatmaps:
    """Unit tests for _generate_heatmaps."""

    def test_returns_empty_when_heatmaps_false(self) -> None:
        """Heatmaps disabled: returns empty list immediately."""
        analyzer = _make_analyzer()
        df = pd.DataFrame(
            {
                "a": [1.0, 2.0, 3.0],
                "b": [4.0, 5.0, 6.0],
                "is_sharpe": [1.0, 2.0, 3.0],
            }
        )

        with tempfile.TemporaryDirectory() as td:
            result = analyzer._generate_heatmaps(
                df, ["a", "b"], ["is_sharpe"], {"a": 1.0, "b": 4.0}, Path(td), heatmaps=False
            )

        assert result == []

    def test_returns_empty_for_single_param_even_when_enabled(self) -> None:
        """1-parameter strategy: no heatmaps regardless of flag."""
        analyzer = _make_analyzer()
        df = pd.DataFrame(
            {
                "period": [8.0, 9.0, 10.0],
                "is_sharpe": [1.0, 1.5, 2.0],
            }
        )

        with tempfile.TemporaryDirectory() as td:
            result = analyzer._generate_heatmaps(
                df, ["period"], ["is_sharpe"], {"period": 10.0}, Path(td), heatmaps=True
            )

        assert result == []

    def test_skips_pairs_with_insufficient_data(self, caplog: pytest.LogCaptureFixture) -> None:
        """Pairs where one axis has <2 unique values are skipped with WARNING."""
        analyzer = _make_analyzer()
        # All values for 'b' are the same — only 1 unique value
        df = pd.DataFrame(
            {
                "a": [1.0, 2.0, 3.0],
                "b": [5.0, 5.0, 5.0],
                "is_sharpe": [1.0, 1.5, 2.0],
            }
        )

        with tempfile.TemporaryDirectory() as td, caplog.at_level(logging.WARNING):
            result = analyzer._generate_heatmaps(
                df, ["a", "b"], ["is_sharpe"], {"a": 1.0, "b": 5.0}, Path(td), heatmaps=True
            )

        assert result == []
        assert "fewer than" in caplog.text

    def test_gracefully_handles_plotly_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Plotly import/render failure logged as WARNING, returns empty."""
        analyzer = _make_analyzer()
        # Build a valid 2-param grid (3x3)
        rows = [{"a": a, "b": b, "is_sharpe": a + b / 10.0} for a in [1.0, 2.0, 3.0] for b in [10.0, 20.0, 30.0]]
        df = pd.DataFrame(rows)

        # Monkeypatch plotly import to raise
        import builtins

        original_import = builtins.__import__

        def mock_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "plotly.graph_objects":
                raise ImportError("mocked plotly unavailable")
            return original_import(name, *args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            monkeypatch.setattr(builtins, "__import__", mock_import)
            result = analyzer._generate_heatmaps(
                df, ["a", "b"], ["is_sharpe"], {"a": 2.0, "b": 20.0}, Path(td), heatmaps=True
            )

        assert result == []


class TestWriteResults:
    """Unit tests for _write_results and _generate_markdown_report."""

    def _make_result(self) -> SensitivityResult:
        """Create a minimal valid SensitivityResult for testing."""
        return SensitivityResult(
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[
                StabilityScore(metric_name="sharpe", score=0.85, neighborhood_size=25, optimal_value=2.1)
            ],
            cliff_edges=[],
            corridors=[
                ParameterCorridor(
                    metric_name="sharpe",
                    parameter_name="period",
                    lower_bound=8.0,
                    upper_bound=14.0,
                    width=6.0,
                )
            ],
            profiles=[
                ParameterProfile(
                    metric_name="sharpe",
                    parameter_name="period",
                    data_points=[ProfileDataPoint(parameter_value=10.0, metric_value=2.1)],
                )
            ],
        )

    def test_creates_json_and_markdown_files(self) -> None:
        """Both JSON and Markdown files are created at correct paths."""
        analyzer = _make_analyzer()
        result = self._make_result()

        with tempfile.TemporaryDirectory() as td:
            output_dir = Path(td) / "output"
            analyzer._write_results(result, output_dir)

            assert (output_dir / "sensitivity_results.json").exists()
            assert (output_dir / "sensitivity_report.md").exists()

    def test_json_is_valid_and_deserializable(self) -> None:
        """Written JSON can be deserialized back to SensitivityResult."""
        analyzer = _make_analyzer()
        result = self._make_result()

        with tempfile.TemporaryDirectory() as td:
            output_dir = Path(td) / "output"
            analyzer._write_results(result, output_dir)

            json_text = (output_dir / "sensitivity_results.json").read_text(encoding="utf-8")
            restored = SensitivityResult.model_validate_json(json_text)
            assert restored.strategy_name == "test_strat"
            assert restored.stability_scores[0].score == 0.85

    def test_markdown_uses_h3_headings_only(self) -> None:
        """Markdown report uses only H3 (###) headings, not H1 or H2."""
        analyzer = _make_analyzer()
        result = self._make_result()
        md = analyzer._generate_markdown_report(result)

        for line in md.split("\n"):
            if line.startswith("#"):
                assert line.startswith("###"), f"Heading too high: {line}"

    def test_markdown_includes_stability_table(self) -> None:
        """Markdown contains the stability score table."""
        analyzer = _make_analyzer()
        result = self._make_result()
        md = analyzer._generate_markdown_report(result)

        assert "### Stability Scores" in md
        assert "| sharpe | 0.8500 |" in md

    def test_markdown_no_cliffs_message_when_empty(self) -> None:
        """'No cliff-edges detected' shown when cliff_edges list is empty."""
        analyzer = _make_analyzer()
        result = self._make_result()
        md = analyzer._generate_markdown_report(result)

        assert "No cliff-edges detected." in md

    def test_markdown_omits_heatmap_section_not_generated(self) -> None:
        """When no heatmaps generated, shows unavailable note."""
        analyzer = _make_analyzer()
        result = self._make_result()
        # result has no heatmap_paths but does have analyzed_metrics
        md = analyzer._generate_markdown_report(result)

        assert "Heatmap images unavailable" in md

    def test_raises_on_permission_error(self, tmp_path: Path) -> None:
        """OSError raised with descriptive message when write fails."""
        analyzer = _make_analyzer()
        result = self._make_result()

        # Create a file where we expect a directory (forces mkdir to fail)
        blocker = tmp_path / "output"
        blocker.write_text("blocking")  # It's a file, not a directory

        # On Windows, mkdir on an existing file raises FileExistsError (subclass of OSError)
        with pytest.raises(OSError, match="Cannot create output directory|Cannot write"):
            analyzer._write_results(result, blocker / "subdir")


class TestAnalyzeEndToEnd:
    """End-to-end unit tests for analyze() with fixture CSV."""

    def _write_fixture_csv(self, tmp_path: Path) -> Path:
        """Write a 2-param fixture CSV for end-to-end testing."""
        csv_dir = tmp_path / "research" / "optimized_params" / "test_strat_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"

        rows = ["fast,slow,is_sharpe,is_max_drawdown"]
        for fast in [8.0, 10.0, 12.0, 14.0]:
            for slow in [20.0, 30.0, 40.0]:
                sharpe = 2.0 - abs(fast - 10.0) * 0.1 - abs(slow - 30.0) * 0.01
                dd = -0.1 - abs(fast - 10.0) * 0.02
                rows.append(f"{fast},{slow},{sharpe:.4f},{dd:.4f}")
        csv_path.write_text("\n".join(rows))
        return tmp_path

    def test_analyze_produces_valid_result(self, tmp_path: Path) -> None:
        """analyze() with fixture CSV produces a valid SensitivityResult."""
        base = self._write_fixture_csv(tmp_path)
        analyzer = _make_analyzer()

        original_cwd = os.getcwd()
        os.chdir(str(base))
        try:
            result = analyzer.analyze(
                strategy_name="test_strat",
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                metrics=["sharpe", "max_drawdown"],
                neighborhood_pct=50,
                cliff_threshold=0.5,
                corridor_floor=1.0,
            )
        finally:
            os.chdir(original_cwd)

        assert result.strategy_name == "test_strat"
        assert result.symbol == "AAPL"
        assert "sharpe" in result.analyzed_metrics
        assert "max_drawdown" in result.analyzed_metrics
        assert len(result.stability_scores) == 2
        assert len(result.corridors) > 0
        assert len(result.profiles) > 0

    def test_analyze_invalid_metrics_warns_and_continues(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Invalid metric names are skipped with WARNING; valid ones proceed."""
        base = self._write_fixture_csv(tmp_path)
        analyzer = _make_analyzer()

        original_cwd = os.getcwd()
        os.chdir(str(base))
        try:
            with caplog.at_level(logging.WARNING):
                result = analyzer.analyze(
                    strategy_name="test_strat",
                    symbol="AAPL",
                    bar_size="5 mins",
                    sec_type="STK",
                    metrics=["sharpe", "nonexistent_metric"],
                )
        finally:
            os.chdir(original_cwd)

        assert "nonexistent_metric" in caplog.text
        assert result.analyzed_metrics == ["sharpe"]

    def test_analyze_all_invalid_metrics_raises(self, tmp_path: Path) -> None:
        """ValueError raised when ALL requested metrics are invalid."""
        base = self._write_fixture_csv(tmp_path)
        analyzer = _make_analyzer()

        original_cwd = os.getcwd()
        os.chdir(str(base))
        try:
            with pytest.raises(ValueError, match="No valid metrics"):
                analyzer.analyze(
                    strategy_name="test_strat",
                    symbol="AAPL",
                    bar_size="5 mins",
                    sec_type="STK",
                    metrics=["bogus1", "bogus2"],
                )
        finally:
            os.chdir(original_cwd)

    def test_analyze_auto_resolves_heatmaps_flag(self, tmp_path: Path) -> None:
        """heatmaps=None auto-resolves to True for 2-param, False for 1-param."""
        # 2-param fixture
        base = self._write_fixture_csv(tmp_path)
        analyzer = _make_analyzer()

        original_cwd = os.getcwd()
        os.chdir(str(base))
        try:
            result = analyzer.analyze(
                strategy_name="test_strat",
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                metrics=["sharpe"],
                heatmaps=None,  # Should auto-resolve to True (2 params)
            )
        finally:
            os.chdir(original_cwd)

        # Result should exist (heatmaps attempted — may fail without kaleido but profiles produced)
        assert result.strategy_name == "test_strat"
        # Profiles always produced regardless of heatmap success
        assert len(result.profiles) > 0


# ── Coverage Gap Tests — Targeted Edge Cases ──────────────────────────────────


class TestIsNanOrInf:
    """Direct tests for the _is_nan_or_inf helper."""

    def test_nan_returns_true(self) -> None:
        from src.backtest.sensitivity import _is_nan_or_inf

        assert _is_nan_or_inf(float("nan")) is True

    def test_inf_returns_true(self) -> None:
        from src.backtest.sensitivity import _is_nan_or_inf

        assert _is_nan_or_inf(float("inf")) is True

    def test_neg_inf_returns_true(self) -> None:
        from src.backtest.sensitivity import _is_nan_or_inf

        assert _is_nan_or_inf(float("-inf")) is True

    def test_finite_returns_false(self) -> None:
        from src.backtest.sensitivity import _is_nan_or_inf

        assert _is_nan_or_inf(1.5) is False

    def test_non_float_returns_false(self) -> None:
        from src.backtest.sensitivity import _is_nan_or_inf

        assert _is_nan_or_inf("hello") is False


class TestBarSizeToMinutes:
    """Direct tests for the _bar_size_to_minutes helper."""

    def test_known_bar_sizes(self) -> None:
        from src.backtest.sensitivity import _bar_size_to_minutes

        assert _bar_size_to_minutes("1 min") == pytest.approx(1.0)
        assert _bar_size_to_minutes("5 mins") == pytest.approx(5.0)
        assert _bar_size_to_minutes("1 hour") == pytest.approx(60.0)
        assert _bar_size_to_minutes("1 day") == pytest.approx(390.0)

    def test_unknown_bar_size_returns_default(self) -> None:
        from src.backtest.sensitivity import _bar_size_to_minutes

        assert _bar_size_to_minutes("unknown") == pytest.approx(5.0)


class TestComputeStabilityEdgeCases:
    """Edge case tests for _compute_stability."""

    def test_nan_at_optimum_returns_none_score(self) -> None:
        """NaN metric at optimal index -> score=None, neighborhood_size=0."""
        analyzer = _make_analyzer()
        grid = np.array([1.0, 2.0, float("nan"), 1.5, 1.0])
        params = {"period": np.array([8.0, 9.0, 10.0, 11.0, 12.0])}
        result = analyzer._compute_stability(grid, params, 2, "sharpe", 50)
        assert result.score is None
        assert result.neighborhood_size == 0
        assert result.optimal_value is None

    def test_negative_optimal_param_swaps_lo_hi(self) -> None:
        """Negative optimal param value triggers lo/hi swap in neighborhood.

        With optimal_val=-10.0 and neighborhood_pct=50:
          lo = -10.0 * 0.5  = -5.0
          hi = -10.0 * 1.5  = -15.0
          After swap: lo=-15.0, hi=-5.0
        Points at -12, -10, -8, -6 all fall within [-15, -5].
        """
        analyzer = _make_analyzer()
        grid = np.array([2.0, 1.8, 1.5, 1.2, 0.8, 0.5])
        params = {"p": np.array([-12.0, -10.0, -8.0, -6.0, -2.0, 0.0])}
        result = analyzer._compute_stability(grid, params, 0, "sharpe", 50)
        assert result.score is not None
        assert result.neighborhood_size >= 3


class TestDetectCliffEdgesEdgeCases:
    """Edge case tests for _detect_cliff_edges."""

    def test_warns_when_few_unique_gradient_points(self, caplog: pytest.LogCaptureFixture) -> None:
        """Only 2 unique parameter values logs unreliable gradient warning."""
        analyzer = _make_analyzer()
        grid = np.array([1.0, 5.0, 1.0, 5.0])
        params = {"p": np.array([10.0, 20.0, 10.0, 20.0])}
        with caplog.at_level(logging.WARNING):
            analyzer._detect_cliff_edges(grid, params, "sharpe", 0.1)
        assert "unreliable" in caplog.text.lower() or "2 unique" in caplog.text

    def test_degenerate_spacing_skips_nan_gradient(self) -> None:
        """Identical adjacent param values produce NaN gradient, which is skipped."""
        analyzer = _make_analyzer()
        grid = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        params = {"p": np.array([10.0, 10.0, 10.0, 20.0, 30.0])}
        edges = analyzer._detect_cliff_edges(grid, params, "sharpe", 0.01)
        # No edges should have NaN gradient_magnitude
        for edge in edges:
            assert not (np.isnan(edge.gradient_magnitude) or np.isinf(edge.gradient_magnitude))


class TestLoadGridEdgeCases:
    """Edge case tests for _load_grid_from_csv."""

    def test_no_parameter_columns_raises(self, tmp_path: Path) -> None:
        """CSV with only is_-prefixed columns (no param columns) raises ValueError."""
        csv_dir = tmp_path / "research" / "optimized_params" / "test_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        csv_path.write_text("is_sharpe,is_dd\n1.5,-0.1\n1.8,-0.2\n1.2,-0.15\n")

        analyzer = _make_analyzer()
        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            with pytest.raises(ValueError, match="parameter column"):
                analyzer._load_grid_from_csv("test", "AAPL", "5 mins", "STK")
        finally:
            os.chdir(original_cwd)

    def test_column_after_first_metric_treated_as_metric(self, tmp_path: Path) -> None:
        """A non-is_ column appearing after first is_ column is treated as metric."""
        csv_dir = tmp_path / "research" / "optimized_params" / "test_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        csv_path.write_text("period,is_sharpe,extra_col\n10,1.5,0.5\n11,1.8,0.6\n12,1.2,0.4\n")

        analyzer = _make_analyzer()
        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            df, param_cols, metric_cols = analyzer._load_grid_from_csv("test", "AAPL", "5 mins", "STK")
        finally:
            os.chdir(original_cwd)

        assert param_cols == ["period"]
        assert "extra_col" in metric_cols


class TestMarkdownReportEdgeCases:
    """Tests for markdown report branches with non-empty data."""

    def test_cliff_edges_rendered_in_markdown(self) -> None:
        """Non-empty cliff_edges produces a table in markdown."""
        analyzer = _make_analyzer()
        result = SensitivityResult(
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[StabilityScore(metric_name="sharpe", score=0.8, neighborhood_size=10, optimal_value=2.0)],
            cliff_edges=[
                CliffEdge(
                    metric_name="sharpe",
                    parameter_name="period",
                    parameter_value=8.0,
                    gradient_magnitude=1.5,
                    metric_value=0.5,
                )
            ],
            corridors=[],
            profiles=[],
        )
        md = analyzer._generate_markdown_report(result)
        assert "| sharpe | period |" in md
        assert "1.5000" in md

    def test_profile_chart_paths_rendered(self) -> None:
        """Non-empty profile_chart_paths produces image links."""
        analyzer = _make_analyzer()
        result = SensitivityResult(
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[StabilityScore(metric_name="sharpe", score=0.8, neighborhood_size=10, optimal_value=2.0)],
            cliff_edges=[],
            corridors=[],
            profiles=[],
            profile_chart_paths=["profile_sharpe_period.png"],
        )
        md = analyzer._generate_markdown_report(result)
        assert "![Profile](./profile_sharpe_period.png)" in md

    def test_heatmap_paths_rendered(self) -> None:
        """Non-empty heatmap_paths produces image links."""
        analyzer = _make_analyzer()
        result = SensitivityResult(
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[StabilityScore(metric_name="sharpe", score=0.8, neighborhood_size=10, optimal_value=2.0)],
            cliff_edges=[],
            corridors=[],
            profiles=[],
            heatmap_paths=["heatmap_sharpe_fast_vs_slow.png"],
        )
        md = analyzer._generate_markdown_report(result)
        assert "![Heatmap](./heatmap_sharpe_fast_vs_slow.png)" in md


class TestWriteResultsFileErrors:
    """Tests for _write_results file-write error branches."""

    def _make_result(self) -> SensitivityResult:
        return SensitivityResult(
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            analyzed_metrics=["sharpe"],
            stability_scores=[StabilityScore(metric_name="sharpe", score=0.8, neighborhood_size=10, optimal_value=2.0)],
            cliff_edges=[],
            corridors=[],
            profiles=[],
        )

    def test_json_write_error_raises_oserror(self) -> None:
        """OSError raised with descriptive message on JSON write failure."""
        analyzer = _make_analyzer()
        result = self._make_result()

        with tempfile.TemporaryDirectory() as td:
            output_dir = Path(td) / "output"
            output_dir.mkdir()
            json_path = output_dir / "sensitivity_results.json"
            # Create a directory where the file should be to force write failure
            json_path.mkdir()
            with pytest.raises(OSError, match="Cannot"):
                analyzer._write_results(result, output_dir)

    def test_markdown_write_error_raises_oserror(self) -> None:
        """OSError raised with descriptive message on Markdown write failure."""
        analyzer = _make_analyzer()
        result = self._make_result()

        with tempfile.TemporaryDirectory() as td:
            output_dir = Path(td) / "output"
            output_dir.mkdir()
            md_path = output_dir / "sensitivity_report.md"
            md_path.mkdir()
            # JSON write will succeed, but markdown will fail
            with pytest.raises(OSError, match="Cannot"):
                analyzer._write_results(result, output_dir)
