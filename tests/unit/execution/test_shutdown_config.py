"""Unit tests for ShutdownConfig per-phase timeout validation.

Feature: graceful-shutdown
Property 14: ShutdownConfig Phase Sum Validation — for any combination of
(p1, p2, p3, p4, total) where p1+p2+p3+p4 > total, constructing ShutdownConfig
SHALL raise ValidationError.

Validates: Requirements 13.3, 13.4
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.core.config import ShutdownConfig


class TestShutdownConfigDefaults:
    """Verify default construction and field values."""

    def test_default_construction_succeeds(self) -> None:
        cfg = ShutdownConfig()
        assert cfg.mode == "full"
        assert cfg.leave_orders_on_exchange is True
        assert cfg.phase1_timeout_seconds == 10
        assert cfg.phase2_timeout_seconds == 10
        assert cfg.phase3_timeout_seconds == 5
        assert cfg.phase4_timeout_seconds == 5
        assert cfg.total_budget_seconds == 30

    def test_default_phase_sum_equals_total(self) -> None:
        """Default values: 10+10+5+5=30 <= 30 — passes."""
        cfg = ShutdownConfig()
        phase_sum = (
            cfg.phase1_timeout_seconds
            + cfg.phase2_timeout_seconds
            + cfg.phase3_timeout_seconds
            + cfg.phase4_timeout_seconds
        )
        assert phase_sum == cfg.total_budget_seconds


class TestShutdownConfigValidCustomValues:
    """Verify valid non-default configurations are accepted."""

    def test_custom_values_within_budget(self) -> None:
        cfg = ShutdownConfig(
            phase1_timeout_seconds=5,
            phase2_timeout_seconds=5,
            phase3_timeout_seconds=5,
            phase4_timeout_seconds=5,
            total_budget_seconds=20,
        )
        assert cfg.phase1_timeout_seconds == 5
        assert cfg.total_budget_seconds == 20

    def test_phase_sum_exactly_equals_total(self) -> None:
        """Boundary: sum equals total exactly — must succeed."""
        cfg = ShutdownConfig(
            phase1_timeout_seconds=10,
            phase2_timeout_seconds=10,
            phase3_timeout_seconds=5,
            phase4_timeout_seconds=5,
            total_budget_seconds=30,
        )
        phase_sum = (
            cfg.phase1_timeout_seconds
            + cfg.phase2_timeout_seconds
            + cfg.phase3_timeout_seconds
            + cfg.phase4_timeout_seconds
        )
        assert phase_sum == cfg.total_budget_seconds

    def test_phase_sum_below_total(self) -> None:
        """Sum below total — must succeed (headroom for early completion)."""
        cfg = ShutdownConfig(
            phase1_timeout_seconds=5,
            phase2_timeout_seconds=5,
            phase3_timeout_seconds=3,
            phase4_timeout_seconds=2,
            total_budget_seconds=30,
        )
        phase_sum = (
            cfg.phase1_timeout_seconds
            + cfg.phase2_timeout_seconds
            + cfg.phase3_timeout_seconds
            + cfg.phase4_timeout_seconds
        )
        assert phase_sum < cfg.total_budget_seconds


class TestShutdownConfigPhaseSumRejection:
    """Verify phase sum exceeding total is rejected."""

    def test_phase_sum_exceeds_total_raises(self) -> None:
        with pytest.raises(ValidationError, match="Sum of phase timeouts"):
            ShutdownConfig(
                phase1_timeout_seconds=10,
                phase2_timeout_seconds=10,
                phase3_timeout_seconds=10,
                phase4_timeout_seconds=10,
                total_budget_seconds=30,
            )

    def test_error_message_includes_sum_and_total(self) -> None:
        with pytest.raises(ValidationError, match=r"40s.*30s"):
            ShutdownConfig(
                phase1_timeout_seconds=10,
                phase2_timeout_seconds=10,
                phase3_timeout_seconds=10,
                phase4_timeout_seconds=10,
                total_budget_seconds=30,
            )

    def test_sum_exceeds_by_one(self) -> None:
        """Boundary: sum is total+1 — must reject."""
        with pytest.raises(ValidationError, match="Sum of phase timeouts"):
            ShutdownConfig(
                phase1_timeout_seconds=10,
                phase2_timeout_seconds=10,
                phase3_timeout_seconds=5,
                phase4_timeout_seconds=6,
                total_budget_seconds=30,
            )


class TestShutdownConfigFieldConstraints:
    """Verify gt=0 constraints on individual fields."""

    def test_phase1_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(phase1_timeout_seconds=0)

    def test_phase2_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(phase2_timeout_seconds=0)

    def test_phase3_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(phase3_timeout_seconds=0)

    def test_phase4_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(phase4_timeout_seconds=0)

    def test_total_budget_zero_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(total_budget_seconds=0)

    def test_negative_phase1_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(phase1_timeout_seconds=-1)

    def test_negative_total_budget_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(total_budget_seconds=-1)


class TestShutdownConfigModeValidation:
    """Verify mode field Literal constraint."""

    def test_invalid_mode_raises(self) -> None:
        with pytest.raises(ValidationError):
            ShutdownConfig(mode="invalid")  # type: ignore[arg-type]

    def test_mode_pause_accepted(self) -> None:
        cfg = ShutdownConfig(mode="pause")
        assert cfg.mode == "pause"

    def test_mode_full_accepted(self) -> None:
        cfg = ShutdownConfig(mode="full")
        assert cfg.mode == "full"


class TestShutdownConfigFrozen:
    """Verify model immutability after construction."""

    def test_phase1_timeout_immutable(self) -> None:
        cfg = ShutdownConfig()
        with pytest.raises(ValidationError):
            cfg.phase1_timeout_seconds = 99  # type: ignore[misc]

    def test_total_budget_immutable(self) -> None:
        cfg = ShutdownConfig()
        with pytest.raises(ValidationError):
            cfg.total_budget_seconds = 99  # type: ignore[misc]

    def test_mode_immutable(self) -> None:
        cfg = ShutdownConfig()
        with pytest.raises(ValidationError):
            cfg.mode = "pause"  # type: ignore[misc]


class TestShutdownConfigProperty14:
    """Hypothesis property test for phase sum validation.

    # Feature: graceful-shutdown, Property 14: ShutdownConfig Phase Sum Validation
    """

    @given(
        p1=st.integers(min_value=1, max_value=30),
        p2=st.integers(min_value=1, max_value=30),
        p3=st.integers(min_value=1, max_value=30),
        p4=st.integers(min_value=1, max_value=30),
        total=st.integers(min_value=1, max_value=120),
    )
    @settings(max_examples=200)
    def test_phase_sum_exceeding_total_always_raises(self, p1: int, p2: int, p3: int, p4: int, total: int) -> None:
        """For any combo where p1+p2+p3+p4 > total, ValidationError is raised."""
        phase_sum = p1 + p2 + p3 + p4
        if phase_sum > total:
            with pytest.raises(ValidationError, match="Sum of phase timeouts"):
                ShutdownConfig(
                    phase1_timeout_seconds=p1,
                    phase2_timeout_seconds=p2,
                    phase3_timeout_seconds=p3,
                    phase4_timeout_seconds=p4,
                    total_budget_seconds=total,
                )

    @given(
        p1=st.integers(min_value=1, max_value=30),
        p2=st.integers(min_value=1, max_value=30),
        p3=st.integers(min_value=1, max_value=30),
        p4=st.integers(min_value=1, max_value=30),
        total=st.integers(min_value=1, max_value=120),
    )
    @settings(max_examples=200)
    def test_phase_sum_within_total_always_succeeds(self, p1: int, p2: int, p3: int, p4: int, total: int) -> None:
        """For any combo where p1+p2+p3+p4 <= total, construction succeeds."""
        phase_sum = p1 + p2 + p3 + p4
        if phase_sum <= total:
            cfg = ShutdownConfig(
                phase1_timeout_seconds=p1,
                phase2_timeout_seconds=p2,
                phase3_timeout_seconds=p3,
                phase4_timeout_seconds=p4,
                total_budget_seconds=total,
            )
            assert cfg.phase1_timeout_seconds == p1
            assert cfg.phase2_timeout_seconds == p2
            assert cfg.phase3_timeout_seconds == p3
            assert cfg.phase4_timeout_seconds == p4
            assert cfg.total_budget_seconds == total
