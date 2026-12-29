"""Unit tests for PortfolioRiskConfig and PortfolioRiskOverrideConfig models.

Tests ONLY the new portfolio risk config models added by Feature 8.3.
Does NOT duplicate any existing test_config.py coverage.
"""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from src.core.config import (
    PortfolioRiskConfig,
    PortfolioRiskOverrideConfig,
    RiskConfig,
    SystemConfig,
)


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _write_config(path: Path, data: dict) -> Path:
    """Write a config dict as YAML to the given path."""
    path.write_text(yaml.dump(data, default_flow_style=False), encoding="utf-8")
    return path


def _minimal_valid_config() -> dict:
    """Minimal valid config dict for SystemConfig instantiation."""
    return {
        "ibkr": {"port": 7497, "trading_mode": "paper"},
        "storage": {},
        "risk": {},
        "capital": {},
        "backtest": {},
        "llm": {},
        "strategy": {},
        "drift": {},
        "logging": {"level": "INFO"},
        "notifications": {},
        "shutdown": {},
        "execution": {},
        "data": {},
    }


# ─── PortfolioRiskConfig defaults ────────────────────────────────────────────


class TestPortfolioRiskConfigDefaults:
    """PortfolioRiskConfig() with no arguments produces all-disabled defaults."""

    def test_default_violation_policy(self) -> None:
        cfg = PortfolioRiskConfig()
        assert cfg.violation_policy == "warn"

    def test_default_max_position_weight_pct(self) -> None:
        cfg = PortfolioRiskConfig()
        assert cfg.max_position_weight_pct == 100.0

    def test_default_max_sector_weight_pct(self) -> None:
        cfg = PortfolioRiskConfig()
        assert cfg.max_sector_weight_pct == 100.0

    def test_default_max_turnover_pct(self) -> None:
        cfg = PortfolioRiskConfig()
        assert cfg.max_turnover_pct == 200.0

    def test_default_max_new_positions(self) -> None:
        cfg = PortfolioRiskConfig()
        assert cfg.max_new_positions == 500

    def test_default_strategy_overrides_empty(self) -> None:
        cfg = PortfolioRiskConfig()
        assert cfg.strategy_overrides == {}


# ─── PortfolioRiskConfig custom values ───────────────────────────────────────


class TestPortfolioRiskConfigCustom:
    """PortfolioRiskConfig accepts valid custom values."""

    def test_custom_violation_policy_reject(self) -> None:
        cfg = PortfolioRiskConfig(violation_policy="reject")
        assert cfg.violation_policy == "reject"

    def test_custom_violation_policy_truncate(self) -> None:
        cfg = PortfolioRiskConfig(violation_policy="truncate")
        assert cfg.violation_policy == "truncate"

    def test_custom_max_position_weight_pct(self) -> None:
        cfg = PortfolioRiskConfig(max_position_weight_pct=10.0)
        assert cfg.max_position_weight_pct == 10.0

    def test_custom_max_sector_weight_pct(self) -> None:
        cfg = PortfolioRiskConfig(max_sector_weight_pct=25.0)
        assert cfg.max_sector_weight_pct == 25.0

    def test_custom_max_turnover_pct(self) -> None:
        cfg = PortfolioRiskConfig(max_turnover_pct=50.0)
        assert cfg.max_turnover_pct == 50.0

    def test_custom_max_new_positions(self) -> None:
        cfg = PortfolioRiskConfig(max_new_positions=10)
        assert cfg.max_new_positions == 10


# ─── PortfolioRiskConfig validation rejections ───────────────────────────────


class TestPortfolioRiskConfigValidation:
    """PortfolioRiskConfig rejects out-of-range and invalid values."""

    def test_max_position_weight_pct_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_position_weight_pct"):
            PortfolioRiskConfig(max_position_weight_pct=0.0)

    def test_max_position_weight_pct_exceeds_100_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_position_weight_pct"):
            PortfolioRiskConfig(max_position_weight_pct=101.0)

    def test_max_sector_weight_pct_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_sector_weight_pct"):
            PortfolioRiskConfig(max_sector_weight_pct=0.0)

    def test_max_sector_weight_pct_exceeds_100_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_sector_weight_pct"):
            PortfolioRiskConfig(max_sector_weight_pct=101.0)

    def test_max_turnover_pct_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_turnover_pct"):
            PortfolioRiskConfig(max_turnover_pct=-1.0)

    def test_max_turnover_pct_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_turnover_pct"):
            PortfolioRiskConfig(max_turnover_pct=0.0)

    def test_max_turnover_pct_exceeds_200_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_turnover_pct"):
            PortfolioRiskConfig(max_turnover_pct=201.0)

    def test_max_new_positions_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_new_positions"):
            PortfolioRiskConfig(max_new_positions=-1)

    def test_max_new_positions_exceeds_500_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_new_positions"):
            PortfolioRiskConfig(max_new_positions=501)

    def test_invalid_violation_policy_rejected(self) -> None:
        with pytest.raises(ValidationError, match="violation_policy"):
            PortfolioRiskConfig(violation_policy="ignore")  # type: ignore[arg-type]


# ─── PortfolioRiskOverrideConfig ─────────────────────────────────────────────


class TestPortfolioRiskOverrideConfig:
    """PortfolioRiskOverrideConfig accepts all-None and partial overrides."""

    def test_all_none_default(self) -> None:
        ovr = PortfolioRiskOverrideConfig()
        assert ovr.violation_policy is None
        assert ovr.max_position_weight_pct is None
        assert ovr.max_sector_weight_pct is None
        assert ovr.max_turnover_pct is None
        assert ovr.max_new_positions is None

    def test_partial_override_position_weight(self) -> None:
        ovr = PortfolioRiskOverrideConfig(max_position_weight_pct=5.0)
        assert ovr.max_position_weight_pct == 5.0
        assert ovr.max_sector_weight_pct is None
        assert ovr.max_turnover_pct is None
        assert ovr.max_new_positions is None

    def test_partial_override_policy(self) -> None:
        ovr = PortfolioRiskOverrideConfig(violation_policy="reject")
        assert ovr.violation_policy == "reject"

    def test_partial_override_multiple_fields(self) -> None:
        ovr = PortfolioRiskOverrideConfig(
            max_position_weight_pct=10.0,
            max_new_positions=3,
        )
        assert ovr.max_position_weight_pct == 10.0
        assert ovr.max_new_positions == 3
        assert ovr.violation_policy is None

    def test_override_out_of_range_position_weight(self) -> None:
        with pytest.raises(ValidationError, match="max_position_weight_pct"):
            PortfolioRiskOverrideConfig(max_position_weight_pct=0.0)

    def test_override_out_of_range_sector_weight(self) -> None:
        with pytest.raises(ValidationError, match="max_sector_weight_pct"):
            PortfolioRiskOverrideConfig(max_sector_weight_pct=101.0)

    def test_override_out_of_range_turnover(self) -> None:
        with pytest.raises(ValidationError, match="max_turnover_pct"):
            PortfolioRiskOverrideConfig(max_turnover_pct=201.0)

    def test_override_out_of_range_new_positions(self) -> None:
        with pytest.raises(ValidationError, match="max_new_positions"):
            PortfolioRiskOverrideConfig(max_new_positions=-1)


# ─── strategy_overrides key validation ───────────────────────────────────────


class TestOverrideKeyValidation:
    """_validate_override_keys enforces the strategy name pattern."""

    def test_valid_key_my_momentum(self) -> None:
        cfg = PortfolioRiskConfig(
            strategy_overrides={"my_momentum": PortfolioRiskOverrideConfig()},
        )
        assert "my_momentum" in cfg.strategy_overrides

    def test_valid_key_single_char(self) -> None:
        cfg = PortfolioRiskConfig(
            strategy_overrides={"a": PortfolioRiskOverrideConfig()},
        )
        assert "a" in cfg.strategy_overrides

    def test_invalid_key_uppercase(self) -> None:
        with pytest.raises(ValidationError, match="My-Strategy"):
            PortfolioRiskConfig(
                strategy_overrides={"My-Strategy": PortfolioRiskOverrideConfig()},
            )

    def test_invalid_key_empty_string(self) -> None:
        with pytest.raises(ValidationError, match="does not match"):
            PortfolioRiskConfig(
                strategy_overrides={"": PortfolioRiskOverrideConfig()},
            )

    def test_invalid_key_exceeds_64_chars(self) -> None:
        long_key = "a" * 65
        with pytest.raises(ValidationError, match="does not match"):
            PortfolioRiskConfig(
                strategy_overrides={long_key: PortfolioRiskOverrideConfig()},
            )

    def test_invalid_key_starts_with_digit(self) -> None:
        with pytest.raises(ValidationError, match="does not match"):
            PortfolioRiskConfig(
                strategy_overrides={"1abc": PortfolioRiskOverrideConfig()},
            )

    def test_valid_key_64_chars(self) -> None:
        key = "a" * 64
        cfg = PortfolioRiskConfig(
            strategy_overrides={key: PortfolioRiskOverrideConfig()},
        )
        assert key in cfg.strategy_overrides


# ─── RiskConfig backward compatibility ───────────────────────────────────────


class TestRiskConfigPortfolioField:
    """RiskConfig integrates PortfolioRiskConfig with backward compatibility."""

    def test_default_portfolio_field(self) -> None:
        risk = RiskConfig()
        assert isinstance(risk.portfolio, PortfolioRiskConfig)
        assert risk.portfolio.violation_policy == "warn"
        assert risk.portfolio.max_position_weight_pct == 100.0

    def test_existing_fields_preserved(self) -> None:
        risk = RiskConfig()
        assert risk.concentration_limit_pct == 30.0
        assert risk.initial_equity_usd == 100_000.0
        assert risk.kill_switch_max_drawdown_pct == 5.0


# ─── SystemConfig YAML loading ───────────────────────────────────────────────


class TestSystemConfigYAMLLoading:
    """SystemConfig loads with and without risk.portfolio section."""

    def test_without_portfolio_section(self) -> None:
        cfg = SystemConfig.model_validate(_minimal_valid_config())
        assert isinstance(cfg.risk.portfolio, PortfolioRiskConfig)
        assert cfg.risk.portfolio.violation_policy == "warn"

    def test_with_portfolio_section(self) -> None:
        data = _minimal_valid_config()
        data["risk"]["portfolio"] = {
            "violation_policy": "reject",
            "max_position_weight_pct": 10.0,
            "max_sector_weight_pct": 25.0,
            "max_turnover_pct": 50.0,
            "max_new_positions": 5,
        }
        cfg = SystemConfig.model_validate(data)
        assert cfg.risk.portfolio.violation_policy == "reject"
        assert cfg.risk.portfolio.max_position_weight_pct == 10.0
        assert cfg.risk.portfolio.max_sector_weight_pct == 25.0
        assert cfg.risk.portfolio.max_turnover_pct == 50.0
        assert cfg.risk.portfolio.max_new_positions == 5

    def test_with_strategy_overrides_in_yaml(self) -> None:
        data = _minimal_valid_config()
        data["risk"]["portfolio"] = {
            "violation_policy": "truncate",
            "strategy_overrides": {
                "my_factor": {
                    "max_position_weight_pct": 5.0,
                },
            },
        }
        cfg = SystemConfig.model_validate(data)
        assert "my_factor" in cfg.risk.portfolio.strategy_overrides
        ovr = cfg.risk.portfolio.strategy_overrides["my_factor"]
        assert ovr.max_position_weight_pct == 5.0
        assert ovr.violation_policy is None

    def test_yaml_file_round_trip(self, tmp_path: Path) -> None:
        data = _minimal_valid_config()
        data["risk"]["portfolio"] = {
            "violation_policy": "reject",
            "max_position_weight_pct": 15.0,
        }
        config_path = _write_config(tmp_path / "config.yaml", data)
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        cfg = SystemConfig.model_validate(loaded)
        assert cfg.risk.portfolio.violation_policy == "reject"
        assert cfg.risk.portfolio.max_position_weight_pct == 15.0


# ─── Frozen immutability ─────────────────────────────────────────────────────


class TestPortfolioRiskConfigFrozen:
    """PortfolioRiskConfig is frozen (immutable)."""

    def test_violation_policy_immutable(self) -> None:
        cfg = PortfolioRiskConfig()
        with pytest.raises(ValidationError):
            cfg.violation_policy = "reject"  # type: ignore[misc]

    def test_max_position_weight_pct_immutable(self) -> None:
        cfg = PortfolioRiskConfig()
        with pytest.raises(ValidationError):
            cfg.max_position_weight_pct = 5.0  # type: ignore[misc]
