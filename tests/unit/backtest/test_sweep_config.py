"""Unit and property tests for SweepConfig hierarchy.

Validates: Requirements 11.3, 11.4
Properties tested:
- Property 16: Weight Validation Rejects Non-Positive Sum
- load_sweep_config valid/invalid YAML
- yaml.safe_load usage verification
"""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.parameter_sweep import (
    MetricWeights,
    PolarityConfig,
    PruningConfig,
    SelectionConfig,
    SweepConfig,
    load_sweep_config,
)
from src.core.errors import SweepConfigurationError


# ── Property 16: Weight Validation Rejects Non-Positive Sum ───────────────────


class TestMetricWeightsValidation:
    """Weights summing to <= 0 must raise ValidationError."""

    def test_default_weights_valid(self) -> None:
        w = MetricWeights()
        total = w.sharpe + w.sortino + w.max_drawdown + w.calmar + w.win_rate + w.profit_factor
        assert total == pytest.approx(1.0)

    def test_all_zero_weights_rejected(self) -> None:
        with pytest.raises(ValidationError):
            MetricWeights(sharpe=0.0, sortino=0.0, max_drawdown=0.0, calmar=0.0, win_rate=0.0, profit_factor=0.0)

    def test_single_positive_weight_accepted(self) -> None:
        w = MetricWeights(sharpe=1.0, sortino=0.0, max_drawdown=0.0, calmar=0.0, win_rate=0.0, profit_factor=0.0)
        assert w.sharpe == 1.0

    def test_negative_weight_rejected_by_field_constraint(self) -> None:
        """ge=0.0 constraint prevents negative individual weights."""
        with pytest.raises(ValidationError):
            MetricWeights(sharpe=-0.5, sortino=0.5, max_drawdown=0.5, calmar=0.0, win_rate=0.0, profit_factor=0.0)

    @given(
        sharpe=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        sortino=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        max_dd=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        calmar=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        win_rate=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        pf=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=200)
    def test_property_positive_sum_passes(
        self,
        sharpe: float,
        sortino: float,
        max_dd: float,
        calmar: float,
        win_rate: float,
        pf: float,
    ) -> None:
        """Any combination with sum > 0 passes validation."""
        total = sharpe + sortino + max_dd + calmar + win_rate + pf
        if total > 0:
            w = MetricWeights(
                sharpe=sharpe,
                sortino=sortino,
                max_drawdown=max_dd,
                calmar=calmar,
                win_rate=win_rate,
                profit_factor=pf,
            )
            actual_total = w.sharpe + w.sortino + w.max_drawdown + w.calmar + w.win_rate + w.profit_factor
            assert actual_total > 0

    @given(
        data=st.data(),
    )
    @settings(max_examples=50)
    def test_property_zero_sum_rejected(self, data: st.DataObject) -> None:
        """All-zero weights always raise ValidationError."""
        with pytest.raises(ValidationError):
            MetricWeights(sharpe=0.0, sortino=0.0, max_drawdown=0.0, calmar=0.0, win_rate=0.0, profit_factor=0.0)


# ── MetricWeights Immutability ────────────────────────────────────────────────


class TestMetricWeightsFrozen:
    def test_cannot_mutate(self) -> None:
        w = MetricWeights()
        with pytest.raises(ValidationError):
            w.sharpe = 0.5  # type: ignore[misc]


# ── PolarityConfig Tests ──────────────────────────────────────────────────────


class TestPolarityConfig:
    def test_defaults(self) -> None:
        p = PolarityConfig()
        assert p.sharpe == "positive"
        assert p.max_drawdown == "positive"  # negative values; less-negative = better = higher
        assert p.avg_winner_duration == "negative"  # positive values; lower = better

    def test_invalid_literal_rejected(self) -> None:
        with pytest.raises(ValidationError):
            PolarityConfig(sharpe="neutral")  # type: ignore[arg-type]

    def test_round_trip(self) -> None:
        p = PolarityConfig()
        restored = PolarityConfig.model_validate_json(p.model_dump_json())
        assert restored == p


# ── PruningConfig Tests ───────────────────────────────────────────────────────


class TestPruningConfig:
    def test_defaults(self) -> None:
        p = PruningConfig()
        assert p.min_trades == 10
        assert p.min_sharpe == 0.0

    def test_negative_min_trades_rejected(self) -> None:
        with pytest.raises(ValidationError):
            PruningConfig(min_trades=-1)


# ── SelectionConfig Tests ─────────────────────────────────────────────────────


class TestSelectionConfig:
    def test_defaults(self) -> None:
        s = SelectionConfig()
        assert s.top_n == 5
        assert s.max_grid_size == 100_000
        assert s.max_memory_mb == 4096

    def test_top_n_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SelectionConfig(top_n=0)

    def test_max_grid_size_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SelectionConfig(max_grid_size=0)

    def test_max_memory_mb_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SelectionConfig(max_memory_mb=64)


# ── SweepConfig Composition Tests ─────────────────────────────────────────────


class TestSweepConfig:
    def test_default_construction(self) -> None:
        cfg = SweepConfig()
        assert cfg.normalization == "min_max"
        assert cfg.metrics.sharpe == pytest.approx(0.30)
        assert cfg.polarity.max_drawdown == "positive"
        assert cfg.selection.top_n == 5
        assert cfg.pruning.min_trades == 10

    def test_round_trip(self) -> None:
        cfg = SweepConfig()
        restored = SweepConfig.model_validate_json(cfg.model_dump_json())
        assert restored == cfg

    def test_invalid_normalization_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SweepConfig(normalization="z_score")  # type: ignore[arg-type]


# ── load_sweep_config Tests ───────────────────────────────────────────────────


class TestLoadSweepConfig:
    def test_load_default_config_file(self) -> None:
        """Load the actual research/sweep_config.yaml and verify defaults."""
        config_path = Path("research/sweep_config.yaml")
        if not config_path.exists():
            pytest.skip("research/sweep_config.yaml not found")
        cfg = load_sweep_config(config_path)
        assert cfg.metrics.sharpe == pytest.approx(0.30)
        assert cfg.metrics.sortino == pytest.approx(0.20)
        assert cfg.metrics.max_drawdown == pytest.approx(0.20)
        assert cfg.polarity.max_drawdown == "positive"
        assert cfg.selection.top_n == 5
        assert cfg.selection.max_grid_size == 100_000
        assert cfg.pruning.min_trades == 10
        assert cfg.pruning.min_sharpe == pytest.approx(0.0)

    def test_nonexistent_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(SweepConfigurationError, match="not found"):
            load_sweep_config(tmp_path / "nonexistent.yaml")

    def test_invalid_yaml_raises(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "bad.yaml"
        bad_file.write_text("metrics:\n  sharpe: [invalid", encoding="utf-8")
        with pytest.raises(SweepConfigurationError, match="Invalid YAML"):
            load_sweep_config(bad_file)

    def test_non_mapping_root_raises(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "list.yaml"
        bad_file.write_text("- item1\n- item2\n", encoding="utf-8")
        with pytest.raises(SweepConfigurationError, match="must be a mapping"):
            load_sweep_config(bad_file)

    def test_invalid_metric_type_raises(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "bad_type.yaml"
        bad_file.write_text("metrics:\n  sharpe: not_a_number\n", encoding="utf-8")
        with pytest.raises(SweepConfigurationError, match="validation failed"):
            load_sweep_config(bad_file)

    def test_empty_file_uses_defaults(self, tmp_path: Path) -> None:
        empty_file = tmp_path / "empty.yaml"
        empty_file.write_text("", encoding="utf-8")
        cfg = load_sweep_config(empty_file)
        assert cfg == SweepConfig()

    def test_partial_override(self, tmp_path: Path) -> None:
        partial_file = tmp_path / "partial.yaml"
        partial_file.write_text(
            "metrics:\n  sharpe: 0.50\n  sortino: 0.50\n  max_drawdown: 0.0\n"
            "  calmar: 0.0\n  win_rate: 0.0\n  profit_factor: 0.0\n",
            encoding="utf-8",
        )
        cfg = load_sweep_config(partial_file)
        assert cfg.metrics.sharpe == pytest.approx(0.50)
        assert cfg.metrics.sortino == pytest.approx(0.50)
        # Selection and pruning use defaults
        assert cfg.selection.top_n == 5
        assert cfg.pruning.min_trades == 10

    def test_uses_safe_load_not_unsafe(self, tmp_path: Path) -> None:
        """Verify that yaml.safe_load is used by testing that a YAML tag is rejected."""
        # yaml.safe_load rejects !!python/object tags; yaml.load would execute them
        malicious_file = tmp_path / "malicious.yaml"
        malicious_file.write_text("metrics: !!python/object:os.system ['echo pwned']\n", encoding="utf-8")
        with pytest.raises(SweepConfigurationError):
            load_sweep_config(malicious_file)
