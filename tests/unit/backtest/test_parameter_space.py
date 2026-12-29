"""Property tests for ParameterSpace and grid construction.

Validates: Requirements 1.6, 1.8, 1.9
Properties tested:
- Property 3: ParameterSpace JSON Round-Trip
- Property 4: Grid Cardinality Invariant
- Property 5: Grid Size Limit Enforcement
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.parameter_sweep import (
    CrossAbove,
    IndicatorDef,
    ParameterSpace,
    ParamRange,
    ThresholdAbove,
    TimeInBars,
    build_param_grid,
)
from src.core.errors import SweepConfigurationError


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_simple_space(param_ranges: dict[str, ParamRange]) -> ParameterSpace:
    """Create a minimal valid ParameterSpace for testing grid logic."""
    return ParameterSpace(
        parameters=param_ranges,
        indicators=[
            IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
        ],
        entry_rule=CrossAbove(indicator_a="fast_sma", indicator_b="fast_sma"),
        exit_rule=TimeInBars(bar_count_param="hold"),
    )


# ── Property 3: ParameterSpace JSON Round-Trip ────────────────────────────────


class TestParameterSpaceRoundTrip:
    """model_dump_json() -> model_validate_json() produces equivalent object."""

    def test_simple_space_round_trip(self) -> None:
        space = ParameterSpace(
            parameters={
                "fast": ParamRange(start=5.0, stop=20.0, step=5.0),
                "slow": ParamRange(start=20.0, stop=50.0, step=10.0),
            },
            indicators=[
                IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
                IndicatorDef(func="sma", input_col="close", param_key="slow", output_name="slow_sma"),
            ],
            entry_rule=CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
            exit_rule=TimeInBars(bar_count_param="hold_period"),
        )
        json_str = space.model_dump_json()
        restored = ParameterSpace.model_validate_json(json_str)
        assert restored == space

    def test_threshold_rules_round_trip(self) -> None:
        space = ParameterSpace(
            parameters={
                "rsi_period": ParamRange(start=14.0, stop=14.0, step=0.0),
                "threshold": ParamRange(start=30.0, stop=70.0, step=10.0),
            },
            indicators=[
                IndicatorDef(func="rsi", input_col="close", param_key="rsi_period", output_name="rsi_val"),
            ],
            entry_rule=ThresholdAbove(indicator="rsi_val", threshold_param="threshold"),
            exit_rule=TimeInBars(bar_count_param="hold"),
        )
        json_str = space.model_dump_json()
        restored = ParameterSpace.model_validate_json(json_str)
        assert restored == space

    def test_empty_parameters_round_trip(self) -> None:
        """Edge case: space with no tunable parameters (single fixed combo)."""
        space = ParameterSpace(
            parameters={},
            indicators=[
                IndicatorDef(func="sma", input_col="close", param_key="p", output_name="x"),
            ],
            entry_rule=CrossAbove(indicator_a="x", indicator_b="x"),
            exit_rule=TimeInBars(bar_count_param="h"),
        )
        json_str = space.model_dump_json()
        restored = ParameterSpace.model_validate_json(json_str)
        assert restored == space


# ── Property 4: Grid Cardinality Invariant ────────────────────────────────────


class TestGridCardinalityInvariant:
    """Cardinality equals product of individual range value-list lengths."""

    def test_single_param_cardinality(self) -> None:
        space = _make_simple_space({"fast": ParamRange(start=5.0, stop=20.0, step=5.0)})
        # Values: [5, 10, 15, 20] = 4
        assert space.grid_cardinality() == 4

    def test_two_param_cardinality(self) -> None:
        space = _make_simple_space(
            {
                "fast": ParamRange(start=5.0, stop=20.0, step=5.0),  # 4 values
                "slow": ParamRange(start=20.0, stop=50.0, step=10.0),  # 4 values
            }
        )
        assert space.grid_cardinality() == 16

    def test_step_zero_cardinality_is_one(self) -> None:
        space = _make_simple_space({"fixed": ParamRange(start=10.0, stop=10.0, step=0.0)})
        assert space.grid_cardinality() == 1

    def test_empty_parameters_cardinality_is_one(self) -> None:
        space = _make_simple_space({})
        assert space.grid_cardinality() == 1

    @given(
        n_params=st.integers(min_value=1, max_value=4),
        n_steps=st.integers(min_value=1, max_value=5),
    )
    @settings(max_examples=100)
    def test_property_cardinality_equals_product(self, n_params: int, n_steps: int) -> None:
        """Cardinality = product of (n_steps+1) for each param (all same size for simplicity)."""
        params = {f"p{i}": ParamRange(start=0.0, stop=float(n_steps), step=1.0) for i in range(n_params)}
        space = _make_simple_space(params)
        expected = (n_steps + 1) ** n_params
        assert space.grid_cardinality() == expected

    def test_grid_length_matches_cardinality(self) -> None:
        space = _make_simple_space(
            {
                "a": ParamRange(start=1.0, stop=3.0, step=1.0),  # 3 values
                "b": ParamRange(start=10.0, stop=20.0, step=5.0),  # 3 values
            }
        )
        grid = build_param_grid(space, max_grid_size=100)
        assert len(grid) == space.grid_cardinality()
        assert len(grid) == 9


# ── Property 5: Grid Size Limit Enforcement ───────────────────────────────────


class TestGridSizeLimitEnforcement:
    """Grid exceeding max_grid_size raises SweepConfigurationError."""

    def test_exceeding_limit_raises(self) -> None:
        space = _make_simple_space(
            {
                "a": ParamRange(start=1.0, stop=100.0, step=1.0),  # 100 values
                "b": ParamRange(start=1.0, stop=100.0, step=1.0),  # 100 values
            }
        )
        # Cardinality = 10000, limit = 5000
        with pytest.raises(SweepConfigurationError) as exc_info:
            build_param_grid(space, max_grid_size=5000)
        assert "10000" in str(exc_info.value)
        assert "5000" in str(exc_info.value)

    def test_exactly_at_limit_passes(self) -> None:
        space = _make_simple_space(
            {
                "a": ParamRange(start=1.0, stop=10.0, step=1.0),  # 10 values
            }
        )
        # Cardinality = 10, limit = 10
        grid = build_param_grid(space, max_grid_size=10)
        assert len(grid) == 10

    def test_one_over_limit_raises(self) -> None:
        space = _make_simple_space(
            {
                "a": ParamRange(start=1.0, stop=11.0, step=1.0),  # 11 values
            }
        )
        with pytest.raises(SweepConfigurationError):
            build_param_grid(space, max_grid_size=10)

    def test_error_message_contains_both_values(self) -> None:
        space = _make_simple_space(
            {
                "x": ParamRange(start=0.0, stop=99.0, step=1.0),  # 100 values
            }
        )
        with pytest.raises(SweepConfigurationError) as exc_info:
            build_param_grid(space, max_grid_size=50)
        error_msg = str(exc_info.value)
        assert "100" in error_msg
        assert "50" in error_msg


# ── Grid Content Validation ───────────────────────────────────────────────────


class TestGridContent:
    """Verify grid produces correct parameter combinations."""

    def test_grid_contains_all_combinations(self) -> None:
        space = _make_simple_space(
            {
                "a": ParamRange(start=1.0, stop=2.0, step=1.0),
                "b": ParamRange(start=10.0, stop=20.0, step=10.0),
            }
        )
        grid = build_param_grid(space, max_grid_size=100)
        assert {"a": 1.0, "b": 10.0} in grid
        assert {"a": 1.0, "b": 20.0} in grid
        assert {"a": 2.0, "b": 10.0} in grid
        assert {"a": 2.0, "b": 20.0} in grid
        assert len(grid) == 4

    def test_empty_params_produces_single_empty_dict(self) -> None:
        space = _make_simple_space({})
        grid = build_param_grid(space, max_grid_size=100)
        assert grid == [{}]

    def test_grid_dicts_have_correct_keys(self) -> None:
        space = _make_simple_space(
            {
                "alpha": ParamRange(start=1.0, stop=3.0, step=1.0),
                "beta": ParamRange(start=0.5, stop=1.5, step=0.5),
            }
        )
        grid = build_param_grid(space, max_grid_size=1000)
        for combo in grid:
            assert set(combo.keys()) == {"alpha", "beta"}


# ── ParameterSpace Immutability ───────────────────────────────────────────────


class TestParameterSpaceImmutability:
    """ParameterSpace is frozen — no mutation after construction."""

    def test_cannot_mutate_parameters(self) -> None:
        space = _make_simple_space({"a": ParamRange(start=1.0, stop=5.0, step=1.0)})
        with pytest.raises(ValidationError):
            space.parameters = {}  # type: ignore[misc]
