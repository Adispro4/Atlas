"""Unit tests for position sizing rule Pydantic models.

Validates field constraints and boundary enforcement for all four
sizing rule types. Guards against future constraint relaxation.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.backtest.sizing_rules import (
    ATRScaledRule,
    FixedFractionalRule,
    FractionalKellyRule,
    SizingComparisonReport,
    SizingMetricsRow,
    VolatilityTargetingRule,
)


# ── FixedFractionalRule Tests ─────────────────────────────────────────────────


class TestFixedFractionalRule:
    def test_default_values(self) -> None:
        rule = FixedFractionalRule()
        assert rule.rule_type == "fixed_fractional"
        assert rule.risk_pct == pytest.approx(0.02)

    def test_custom_risk_pct(self) -> None:
        rule = FixedFractionalRule(risk_pct=0.05)
        assert rule.risk_pct == pytest.approx(0.05)

    def test_zero_risk_pct_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FixedFractionalRule(risk_pct=0.0)

    def test_negative_risk_pct_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FixedFractionalRule(risk_pct=-0.01)

    def test_risk_pct_above_one_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FixedFractionalRule(risk_pct=1.01)

    def test_risk_pct_exactly_one_accepted(self) -> None:
        rule = FixedFractionalRule(risk_pct=1.0)
        assert rule.risk_pct == 1.0

    def test_frozen(self) -> None:
        rule = FixedFractionalRule()
        with pytest.raises(ValidationError):
            rule.risk_pct = 0.05  # type: ignore[misc]

    def test_json_round_trip(self) -> None:
        rule = FixedFractionalRule(risk_pct=0.03)
        restored = FixedFractionalRule.model_validate_json(rule.model_dump_json())
        assert restored == rule


# ── ATRScaledRule Tests ───────────────────────────────────────────────────────


class TestATRScaledRule:
    def test_default_values(self) -> None:
        rule = ATRScaledRule()
        assert rule.rule_type == "atr_scaled"
        assert rule.atr_period == 14
        assert rule.risk_pct == pytest.approx(0.02)
        assert rule.atr_multiplier == pytest.approx(2.0)

    def test_atr_period_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ATRScaledRule(atr_period=1)

    def test_atr_period_above_maximum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ATRScaledRule(atr_period=201)

    def test_atr_period_at_minimum_accepted(self) -> None:
        rule = ATRScaledRule(atr_period=2)
        assert rule.atr_period == 2

    def test_atr_multiplier_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ATRScaledRule(atr_multiplier=0.0)

    def test_atr_multiplier_above_maximum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ATRScaledRule(atr_multiplier=10.1)

    def test_json_round_trip(self) -> None:
        rule = ATRScaledRule(atr_period=20, risk_pct=0.01, atr_multiplier=3.0)
        restored = ATRScaledRule.model_validate_json(rule.model_dump_json())
        assert restored == rule


# ── VolatilityTargetingRule Tests ─────────────────────────────────────────────


class TestVolatilityTargetingRule:
    def test_default_values(self) -> None:
        rule = VolatilityTargetingRule()
        assert rule.rule_type == "vol_targeting"
        assert rule.target_vol == pytest.approx(0.15)
        assert rule.lookback_days == 20

    def test_target_vol_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            VolatilityTargetingRule(target_vol=0.0)

    def test_target_vol_above_one_rejected(self) -> None:
        with pytest.raises(ValidationError):
            VolatilityTargetingRule(target_vol=1.01)

    def test_lookback_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            VolatilityTargetingRule(lookback_days=4)

    def test_lookback_above_maximum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            VolatilityTargetingRule(lookback_days=253)

    def test_json_round_trip(self) -> None:
        rule = VolatilityTargetingRule(target_vol=0.20, lookback_days=30)
        restored = VolatilityTargetingRule.model_validate_json(rule.model_dump_json())
        assert restored == rule


# ── FractionalKellyRule Tests ─────────────────────────────────────────────────


class TestFractionalKellyRule:
    def test_default_values(self) -> None:
        rule = FractionalKellyRule()
        assert rule.rule_type == "kelly"
        assert rule.kelly_fraction == pytest.approx(0.25)
        assert rule.lookback_trades == 20

    def test_kelly_fraction_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FractionalKellyRule(kelly_fraction=0.0)

    def test_kelly_fraction_above_one_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FractionalKellyRule(kelly_fraction=1.01)

    def test_lookback_trades_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FractionalKellyRule(lookback_trades=4)

    def test_lookback_trades_above_maximum_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FractionalKellyRule(lookback_trades=201)

    def test_json_round_trip(self) -> None:
        rule = FractionalKellyRule(kelly_fraction=0.5, lookback_trades=50)
        restored = FractionalKellyRule.model_validate_json(rule.model_dump_json())
        assert restored == rule


# ── Output Model Tests ────────────────────────────────────────────────────────


class TestSizingOutputModels:
    def test_metrics_row_construction(self) -> None:
        row = SizingMetricsRow(
            rule_name="fixed_fractional",
            rule_type="fixed_fractional",
            parameters={"risk_pct": 0.02},
            sharpe=1.5,
            sortino=2.0,
            max_drawdown=-0.1,
            calmar=3.0,
            win_rate=0.6,
            profit_factor=2.0,
        )
        assert row.rule_name == "fixed_fractional"
        assert row.sharpe == pytest.approx(1.5)

    def test_comparison_report_construction(self) -> None:
        baseline = SizingMetricsRow(
            rule_name="all_in",
            rule_type="all_in",
            parameters={},
            sharpe=1.0,
            sortino=1.5,
            max_drawdown=-0.2,
            calmar=2.0,
            win_rate=0.5,
            profit_factor=1.5,
        )
        rule_row = SizingMetricsRow(
            rule_name="atr_scaled",
            rule_type="atr_scaled",
            parameters={"atr_period": 14, "risk_pct": 0.02},
            sharpe=1.8,
            sortino=2.2,
            max_drawdown=-0.08,
            calmar=4.0,
            win_rate=0.55,
            profit_factor=2.5,
        )
        report = SizingComparisonReport(
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            oos_bar_count=150,
            baseline=baseline,
            rules=[rule_row],
        )
        assert report.strategy_name == "test_strat"
        assert len(report.rules) == 1
        assert report.rules[0].sharpe > report.baseline.sharpe

    def test_comparison_report_json_round_trip(self) -> None:
        baseline = SizingMetricsRow(
            rule_name="all_in",
            rule_type="all_in",
            parameters={},
            sharpe=1.0,
            sortino=1.5,
            max_drawdown=-0.2,
            calmar=2.0,
            win_rate=0.5,
            profit_factor=1.5,
        )
        report = SizingComparisonReport(
            strategy_name="test",
            symbol="MSFT",
            bar_size="1 day",
            oos_bar_count=100,
            baseline=baseline,
            rules=[],
        )
        restored = SizingComparisonReport.model_validate_json(report.model_dump_json())
        assert restored == report
