"""Unit tests for ExecutionConfig universe strategy fields and validators.

Tests cover:
  - Default value acceptance (all existing tests must continue passing)
  - Time ordering constraints (wake < deadline < eod_refresh; retry < wake)
  - HH:MM format validation
  - Strategy name format validation (no path separators, no dots)
  - Field boundary values (weekly_rebalance_day, min_fresh_data_pct, etc.)
  - Capital weight warning on SystemConfig
  - Frozen model immutability

Requirements traced: Req 16.1, 16.2, 16.3, 16.4, 16.5, 16.6, 16.7.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from src.core.config import (
    CapitalConfig,
    ExecutionConfig,
    SystemConfig,
    UniverseBracketOverrideConfig,
)
from src.core.errors import ConfigurationError


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _exec_cfg(**overrides: object) -> ExecutionConfig:
    """Build an ExecutionConfig with universe-safe defaults, overridable per-field."""
    defaults: dict[str, object] = {
        "daily_wake_time_et": "09:00",
        "order_submission_deadline_et": "09:20",
        "eod_refresh_time_et": "16:30",
        "eod_refresh_retry_time_et": "08:00",
        "eod_refresh_retry_enabled": True,
    }
    defaults.update(overrides)
    return ExecutionConfig(**defaults)  # type: ignore[arg-type]


# ─── Test Classes ─────────────────────────────────────────────────────────────


class TestUniverseConfigDefaults:
    """Verify all new universe fields have valid defaults that pass validation."""

    def test_bare_default_construction(self) -> None:
        """ExecutionConfig() with no args must succeed (backward compat)."""
        cfg = ExecutionConfig()
        assert cfg.universe_strategies == []
        assert cfg.daily_wake_time_et == "09:00"
        assert cfg.weekly_rebalance_day == 0
        assert cfg.order_submission_deadline_et == "09:20"
        assert cfg.eod_refresh_time_et == "16:30"
        assert cfg.eod_refresh_enabled is True
        assert cfg.snapshot_timeout_sec == 10
        assert cfg.snapshot_failure_alert_threshold_pct == 0.0
        assert cfg.stale_inline_refresh_max == 10
        assert cfg.min_fresh_data_pct == 90.0
        assert cfg.universe_bracket_overrides == {}
        assert cfg.eod_refresh_retry_time_et == "08:00"
        assert cfg.eod_refresh_retry_enabled is True

    def test_bracket_override_config_defaults(self) -> None:
        """UniverseBracketOverrideConfig optional fields have correct defaults."""
        cfg = UniverseBracketOverrideConfig(bracket_policy="exempt")
        assert cfg.atr_period == 14
        assert cfg.stop_loss_atr_multiplier == 2.0
        assert cfg.take_profit_atr_multiplier == 3.0

    def test_bracket_override_atr_bracket_policy(self) -> None:
        """atr_bracket is a valid bracket_policy value."""
        cfg = UniverseBracketOverrideConfig(bracket_policy="atr_bracket", atr_period=20)
        assert cfg.bracket_policy == "atr_bracket"
        assert cfg.atr_period == 20

    def test_bracket_override_invalid_policy_raises(self) -> None:
        """Invalid bracket_policy values are rejected."""
        with pytest.raises(ValidationError, match="bracket_policy"):
            UniverseBracketOverrideConfig(bracket_policy="invalid")  # type: ignore[arg-type]


class TestUniverseTimeOrdering:
    """Verify time ordering constraints raise ConfigurationError on violation."""

    def test_wake_after_deadline_raises(self) -> None:
        """daily_wake_time_et >= order_submission_deadline_et → ConfigurationError."""
        with pytest.raises(ConfigurationError, match="strictly before"):
            _exec_cfg(daily_wake_time_et="16:00", order_submission_deadline_et="09:20")

    def test_wake_equal_to_deadline_raises(self) -> None:
        """Exact equality is also a violation (not strictly before)."""
        with pytest.raises(ConfigurationError, match="strictly before"):
            _exec_cfg(daily_wake_time_et="09:20", order_submission_deadline_et="09:20")

    def test_eod_refresh_before_deadline_raises(self) -> None:
        """eod_refresh_time_et <= order_submission_deadline_et → ConfigurationError."""
        with pytest.raises(ConfigurationError, match="strictly after"):
            _exec_cfg(eod_refresh_time_et="09:10", order_submission_deadline_et="09:20")

    def test_eod_refresh_equal_to_deadline_raises(self) -> None:
        """Exact equality is also a violation (not strictly after)."""
        with pytest.raises(ConfigurationError, match="strictly after"):
            _exec_cfg(eod_refresh_time_et="09:20", order_submission_deadline_et="09:20")

    def test_deadline_too_close_to_the_opening_auction_raises(self) -> None:
        with pytest.raises(ConfigurationError, match="opening auction"):
            _exec_cfg(order_submission_deadline_et="09:26")

    def test_retry_after_wake_raises_when_enabled(self) -> None:
        """eod_refresh_retry_time_et >= daily_wake_time_et when retry enabled → error."""
        with pytest.raises(ConfigurationError, match="strictly before"):
            _exec_cfg(
                eod_refresh_retry_time_et="16:00",
                daily_wake_time_et="09:00",
                eod_refresh_retry_enabled=True,
            )

    def test_retry_equal_to_wake_raises_when_enabled(self) -> None:
        """Exact equality for retry vs wake is also a violation."""
        with pytest.raises(ConfigurationError, match="strictly before"):
            _exec_cfg(
                eod_refresh_retry_time_et="09:00",
                daily_wake_time_et="09:00",
                eod_refresh_retry_enabled=True,
            )

    def test_retry_after_wake_ok_when_disabled(self) -> None:
        """When retry is disabled, ordering constraint is not checked."""
        cfg = _exec_cfg(
            eod_refresh_retry_time_et="16:00",
            daily_wake_time_et="09:00",
            eod_refresh_retry_enabled=False,
        )
        assert cfg.eod_refresh_retry_time_et == "16:00"

    def test_valid_ordering_accepted(self) -> None:
        """A valid ordering passes without error."""
        cfg = _exec_cfg(
            daily_wake_time_et="09:00",
            order_submission_deadline_et="09:20",
            eod_refresh_time_et="16:30",
            eod_refresh_retry_time_et="08:00",
        )
        assert cfg.daily_wake_time_et == "09:00"


class TestUniverseTimeFormat:
    """Verify HH:MM format validation for all four time fields."""

    @pytest.mark.parametrize("bad_value", ["25:00", "1:30", "abc", "24:00", "12:60", "", "15:5"])
    def test_invalid_wake_time_format(self, bad_value: str) -> None:
        """Invalid HH:MM for daily_wake_time_et raises ConfigurationError."""
        with pytest.raises(ConfigurationError, match="not valid HH:MM"):
            _exec_cfg(daily_wake_time_et=bad_value)

    @pytest.mark.parametrize("bad_value", ["25:00", "1:30", "abc"])
    def test_invalid_deadline_format(self, bad_value: str) -> None:
        """Invalid HH:MM for order_submission_deadline_et raises ConfigurationError."""
        with pytest.raises(ConfigurationError, match="not valid HH:MM"):
            _exec_cfg(order_submission_deadline_et=bad_value)

    @pytest.mark.parametrize("bad_value", ["25:00", "1:30", "abc"])
    def test_invalid_eod_refresh_format(self, bad_value: str) -> None:
        """Invalid HH:MM for eod_refresh_time_et raises ConfigurationError."""
        with pytest.raises(ConfigurationError, match="not valid HH:MM"):
            _exec_cfg(eod_refresh_time_et=bad_value)

    @pytest.mark.parametrize("bad_value", ["25:00", "1:30", "abc"])
    def test_invalid_retry_format(self, bad_value: str) -> None:
        """Invalid HH:MM for eod_refresh_retry_time_et raises ConfigurationError."""
        with pytest.raises(ConfigurationError, match="not valid HH:MM"):
            _exec_cfg(eod_refresh_retry_time_et=bad_value)

    def test_valid_boundary_times(self) -> None:
        """00:00 and 23:59 are valid HH:MM values."""
        cfg = _exec_cfg(
            daily_wake_time_et="00:00",
            order_submission_deadline_et="00:01",
            eod_refresh_time_et="23:59",
            eod_refresh_retry_time_et="00:00",
            eod_refresh_retry_enabled=False,
        )
        assert cfg.daily_wake_time_et == "00:00"
        assert cfg.eod_refresh_time_et == "23:59"


class TestUniverseStrategyNames:
    """Verify strategy name format validation."""

    @pytest.mark.parametrize(
        "bad_name",
        [
            "my/strategy",
            "my\\strategy",
            "my.strategy",
            "MyStrategy",
            "1strategy",
            "_strategy",
            "",
            "a" * 65,  # exceeds 64 char limit
        ],
    )
    def test_invalid_names_rejected(self, bad_name: str) -> None:
        """Names with path separators, dots, uppercase, etc. raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match="no path separators"):
            _exec_cfg(universe_strategies=[bad_name])

    def test_valid_name_accepted(self) -> None:
        """A valid snake_case name passes validation."""
        cfg = _exec_cfg(universe_strategies=["momentum_large_cap"])
        assert cfg.universe_strategies == ["momentum_large_cap"]

    def test_multiple_valid_names(self) -> None:
        """Multiple valid names accepted."""
        names = ["alpha_one", "beta2", "c"]
        cfg = _exec_cfg(universe_strategies=names)
        assert cfg.universe_strategies == names

    def test_max_length_name_accepted(self) -> None:
        """A 64-character name is at the limit and should be accepted."""
        name = "a" * 64
        cfg = _exec_cfg(universe_strategies=[name])
        assert cfg.universe_strategies == [name]


class TestUniverseFieldBoundaries:
    """Verify Pydantic field-level constraints (ge, le, gt, etc.)."""

    def test_weekly_rebalance_day_below_range(self) -> None:
        """weekly_rebalance_day < 0 raises ValidationError."""
        with pytest.raises(ValidationError, match="weekly_rebalance_day"):
            _exec_cfg(weekly_rebalance_day=-1)

    def test_weekly_rebalance_day_above_range(self) -> None:
        """weekly_rebalance_day > 4 raises ValidationError."""
        with pytest.raises(ValidationError, match="weekly_rebalance_day"):
            _exec_cfg(weekly_rebalance_day=5)

    def test_weekly_rebalance_day_boundary_values(self) -> None:
        """0 and 4 are both accepted (Mon and Fri)."""
        assert _exec_cfg(weekly_rebalance_day=0).weekly_rebalance_day == 0
        assert _exec_cfg(weekly_rebalance_day=4).weekly_rebalance_day == 4

    def test_min_fresh_data_pct_zero_rejected(self) -> None:
        """min_fresh_data_pct must be > 0.0 (gt=0.0), so 0.0 is rejected."""
        with pytest.raises(ValidationError, match="min_fresh_data_pct"):
            _exec_cfg(min_fresh_data_pct=0.0)

    def test_min_fresh_data_pct_100_accepted(self) -> None:
        """100.0 is within bounds (le=100.0)."""
        cfg = _exec_cfg(min_fresh_data_pct=100.0)
        assert cfg.min_fresh_data_pct == 100.0

    def test_min_fresh_data_pct_above_100_rejected(self) -> None:
        """Values above 100.0 are rejected (le=100.0)."""
        with pytest.raises(ValidationError, match="min_fresh_data_pct"):
            _exec_cfg(min_fresh_data_pct=100.1)

    def test_snapshot_timeout_sec_zero_rejected(self) -> None:
        """snapshot_timeout_sec must be >= 1."""
        with pytest.raises(ValidationError, match="snapshot_timeout_sec"):
            _exec_cfg(snapshot_timeout_sec=0)

    def test_stale_inline_refresh_max_above_50_rejected(self) -> None:
        """stale_inline_refresh_max must be <= 50."""
        with pytest.raises(ValidationError, match="stale_inline_refresh_max"):
            _exec_cfg(stale_inline_refresh_max=51)

    def test_bracket_override_atr_period_below_2_rejected(self) -> None:
        """atr_period must be >= 2."""
        with pytest.raises(ValidationError, match="atr_period"):
            UniverseBracketOverrideConfig(bracket_policy="atr_bracket", atr_period=1)

    def test_bracket_override_stop_loss_multiplier_zero_rejected(self) -> None:
        """stop_loss_atr_multiplier must be > 0.0."""
        with pytest.raises(ValidationError, match="stop_loss_atr_multiplier"):
            UniverseBracketOverrideConfig(bracket_policy="atr_bracket", stop_loss_atr_multiplier=0.0)


class TestUniverseCapitalWeightWarning:
    """Verify SystemConfig warns when universe strategies lack capital weights."""

    def test_missing_weight_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """A universe strategy missing from capital.strategy_weights logs WARNING."""
        with caplog.at_level(logging.WARNING, logger="src.core.config"):
            SystemConfig(
                execution=_exec_cfg(universe_strategies=["my_universe"]),
                capital=CapitalConfig(strategy_weights={}),
            )
        assert any("my_universe" in r.message and "zero capital" in r.message for r in caplog.records)

    def test_present_weight_no_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """A universe strategy present in capital.strategy_weights produces no warning."""
        with caplog.at_level(logging.WARNING, logger="src.core.config"):
            SystemConfig(
                execution=_exec_cfg(universe_strategies=["my_universe"]),
                capital=CapitalConfig(strategy_weights={"my_universe": 0.5}),
            )
        assert not any("my_universe" in r.message for r in caplog.records)

    def test_empty_universe_strategies_no_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Empty universe_strategies list produces no warnings."""
        with caplog.at_level(logging.WARNING, logger="src.core.config"):
            SystemConfig()
        assert not any("zero capital" in r.message for r in caplog.records)


class TestUniverseConfigFrozen:
    """Verify that universe-related fields are immutable after construction."""

    def test_cannot_mutate_universe_strategies(self) -> None:
        """Attempting to set universe_strategies on a frozen model raises."""
        cfg = _exec_cfg()
        with pytest.raises(ValidationError):
            cfg.universe_strategies = ["new"]  # type: ignore[misc]

    def test_cannot_mutate_daily_wake_time(self) -> None:
        """Attempting to set daily_wake_time_et on a frozen model raises."""
        cfg = _exec_cfg()
        with pytest.raises(ValidationError):
            cfg.daily_wake_time_et = "10:00"  # type: ignore[misc]

    def test_bracket_override_frozen(self) -> None:
        """UniverseBracketOverrideConfig is frozen."""
        cfg = UniverseBracketOverrideConfig(bracket_policy="exempt")
        with pytest.raises(ValidationError):
            cfg.atr_period = 20  # type: ignore[misc]
