# Feature: execution-manager-risk-gate
# Task 3.3: Unit tests for data model construction and immutability
"""Unit tests for the Layer 1 leaf data structures.

Tests verify:
  - ``BracketPolicy`` enum values and membership.
  - ``GateResult`` construction, default values, and immutability.
  - ``VirtualPosition`` construction with Decimal fields and immutability.
  - ``OrderResult`` construction with all status variants and immutability.

All models are frozen dataclasses (or StrEnum) — attribute assignment
after construction must raise ``FrozenInstanceError`` (which surfaces
as ``dataclasses.FrozenInstanceError`` or ``AttributeError``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from src.execution.orders.execution import OrderResult, VirtualPosition
from src.execution.orders.risk import BracketPolicy, GateResult


# ══════════════════════════════════════════════════════════════════════════════
# BracketPolicy tests
# ══════════════════════════════════════════════════════════════════════════════


class TestBracketPolicy:
    """Tests for BracketPolicy StrEnum."""

    def test_mandatory_value(self) -> None:
        assert BracketPolicy.MANDATORY.value == "mandatory"

    def test_exempt_value(self) -> None:
        assert BracketPolicy.EXEMPT.value == "exempt"

    def test_exactly_two_members(self) -> None:
        """No extra members beyond MANDATORY and EXEMPT."""
        assert set(BracketPolicy) == {BracketPolicy.MANDATORY, BracketPolicy.EXEMPT}

    def test_is_str_subclass(self) -> None:
        """BracketPolicy members are strings (StrEnum contract)."""
        assert isinstance(BracketPolicy.MANDATORY, str)
        assert isinstance(BracketPolicy.EXEMPT, str)

    def test_string_comparison(self) -> None:
        """StrEnum members compare equal to their string values."""
        assert BracketPolicy.MANDATORY == "mandatory"
        assert BracketPolicy.EXEMPT == "exempt"

    def test_construction_from_value(self) -> None:
        """Can construct from string value."""
        assert BracketPolicy("mandatory") is BracketPolicy.MANDATORY
        assert BracketPolicy("exempt") is BracketPolicy.EXEMPT

    def test_invalid_value_raises(self) -> None:
        """Unknown string value raises ValueError."""
        with pytest.raises(ValueError, match="not a valid"):
            BracketPolicy("invalid")


# ══════════════════════════════════════════════════════════════════════════════
# GateResult tests
# ══════════════════════════════════════════════════════════════════════════════


class TestGateResult:
    """Tests for GateResult frozen dataclass."""

    # ── Construction with all fields ─────────────────────────────────────

    def test_construction_all_fields(self) -> None:
        gr = GateResult(
            outcome="rejected",
            gate_number=3,
            rejection_reason="no_fly_zone",
            final_quantity=Decimal("0"),
        )
        assert gr.outcome == "rejected"
        assert gr.gate_number == 3
        assert gr.rejection_reason == "no_fly_zone"
        assert gr.final_quantity == Decimal("0")

    def test_construction_accepted(self) -> None:
        gr = GateResult(
            outcome="accepted",
            gate_number=10,
            final_quantity=Decimal("100"),
        )
        assert gr.outcome == "accepted"
        assert gr.gate_number == 10
        assert gr.rejection_reason is None
        assert gr.final_quantity == Decimal("100")

    def test_construction_truncated(self) -> None:
        gr = GateResult(
            outcome="truncated",
            gate_number=5,
            final_quantity=Decimal("75"),
        )
        assert gr.outcome == "truncated"
        assert gr.gate_number == 5
        assert gr.rejection_reason is None
        assert gr.final_quantity == Decimal("75")

    # ── Default values ───────────────────────────────────────────────────

    def test_default_rejection_reason_is_none(self) -> None:
        gr = GateResult(outcome="accepted", gate_number=10)
        assert gr.rejection_reason is None

    def test_default_final_quantity_is_zero(self) -> None:
        gr = GateResult(outcome="rejected", gate_number=1)
        assert gr.final_quantity == Decimal("0")
        assert isinstance(gr.final_quantity, Decimal)

    # ── Immutability ─────────────────────────────────────────────────────

    def test_frozen_outcome(self) -> None:
        gr = GateResult(outcome="accepted", gate_number=10)
        with pytest.raises(AttributeError):
            gr.outcome = "rejected"  # type: ignore[misc]

    def test_frozen_gate_number(self) -> None:
        gr = GateResult(outcome="accepted", gate_number=10)
        with pytest.raises(AttributeError):
            gr.gate_number = 5  # type: ignore[misc]

    def test_frozen_rejection_reason(self) -> None:
        gr = GateResult(outcome="rejected", gate_number=1, rejection_reason="kill_switch")
        with pytest.raises(AttributeError):
            gr.rejection_reason = "other"  # type: ignore[misc]

    def test_frozen_final_quantity(self) -> None:
        gr = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("50"))
        with pytest.raises(AttributeError):
            gr.final_quantity = Decimal("100")  # type: ignore[misc]

    # ── Decimal type preserved ───────────────────────────────────────────

    def test_final_quantity_is_decimal(self) -> None:
        gr = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("99.5"))
        assert isinstance(gr.final_quantity, Decimal)


# ══════════════════════════════════════════════════════════════════════════════
# VirtualPosition tests
# ══════════════════════════════════════════════════════════════════════════════


class TestVirtualPosition:
    """Tests for VirtualPosition frozen dataclass."""

    @pytest.fixture
    def sample_time(self) -> datetime:
        return datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC)

    # ── Construction with all fields ─────────────────────────────────────

    def test_construction_long_position(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="test_strategy",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150.50"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=12345,
            unrealized_pnl=Decimal("50.00"),
            realized_pnl=Decimal("0"),
        )
        assert vp.strategy_name == "test_strategy"
        assert vp.symbol == "AAPL"
        assert vp.side == "LONG"
        assert vp.quantity == Decimal("100")
        assert vp.avg_entry_price == Decimal("150.50")
        assert vp.entry_time == sample_time
        assert vp.last_update_time == sample_time
        assert vp.perm_id == 12345
        assert vp.unrealized_pnl == Decimal("50.00")
        assert vp.realized_pnl == Decimal("0")

    def test_construction_short_position(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="momentum_v1",
            symbol="SPY",
            side="SHORT",
            quantity=Decimal("-50"),
            avg_entry_price=Decimal("450.00"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=67890,
            unrealized_pnl=Decimal("-25.00"),
            realized_pnl=Decimal("100.00"),
        )
        assert vp.side == "SHORT"
        assert vp.quantity == Decimal("-50")

    def test_construction_flat_position(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="ma_cross",
            symbol="MSFT",
            side="FLAT",
            quantity=Decimal("0"),
            avg_entry_price=Decimal("0"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=None,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("250.00"),
        )
        assert vp.side == "FLAT"
        assert vp.quantity == Decimal("0")
        assert vp.perm_id is None
        assert vp.realized_pnl == Decimal("250.00")

    # ── Decimal types preserved ──────────────────────────────────────────

    def test_quantity_is_decimal(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
        )
        assert isinstance(vp.quantity, Decimal)
        assert isinstance(vp.avg_entry_price, Decimal)
        assert isinstance(vp.unrealized_pnl, Decimal)
        assert isinstance(vp.realized_pnl, Decimal)

    # ── Immutability ─────────────────────────────────────────────────────

    def test_frozen_strategy_name(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
        )
        with pytest.raises(AttributeError):
            vp.strategy_name = "other"  # type: ignore[misc]

    def test_frozen_quantity(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
        )
        with pytest.raises(AttributeError):
            vp.quantity = Decimal("200")  # type: ignore[misc]

    def test_frozen_side(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
        )
        with pytest.raises(AttributeError):
            vp.side = "SHORT"  # type: ignore[misc]

    def test_frozen_perm_id(self, sample_time: datetime) -> None:
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=None,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
        )
        with pytest.raises(AttributeError):
            vp.perm_id = 999  # type: ignore[misc]


# ══════════════════════════════════════════════════════════════════════════════
# OrderResult tests
# ══════════════════════════════════════════════════════════════════════════════


class TestOrderResult:
    """Tests for OrderResult frozen dataclass."""

    # ── Construction with all status variants ────────────────────────────

    @pytest.mark.parametrize(
        "status",
        [
            "submitted",
            "rejected",
            "validation_error",
            "no_action",
            "no_delta",
            "aborted_kill_switch",
            "submit_failed",
            "audit_write_failed",
        ],
    )
    def test_construction_all_status_variants(self, status: str) -> None:
        orr = OrderResult(status=status)
        assert orr.status == status

    def test_construction_submitted_with_order_id(self) -> None:
        orr = OrderResult(status="submitted", order_id=42)
        assert orr.status == "submitted"
        assert orr.order_id == 42

    def test_construction_rejected_with_gate_result(self) -> None:
        gr = GateResult(
            outcome="rejected",
            gate_number=3,
            rejection_reason="no_fly_zone",
        )
        orr = OrderResult(
            status="rejected",
            rejection_reason="no_fly_zone",
            gate_result=gr,
        )
        assert orr.status == "rejected"
        assert orr.rejection_reason == "no_fly_zone"
        assert orr.gate_result is gr
        assert orr.gate_result.gate_number == 3

    def test_construction_validation_error_with_reason(self) -> None:
        orr = OrderResult(
            status="validation_error",
            rejection_reason="invalid strategy_name: 'BAD_NAME'",
        )
        assert orr.status == "validation_error"
        assert "BAD_NAME" in orr.rejection_reason  # type: ignore[operator]

    # ── Default values ───────────────────────────────────────────────────

    def test_default_order_id_is_none(self) -> None:
        orr = OrderResult(status="no_action")
        assert orr.order_id is None

    def test_default_perm_id_is_none(self) -> None:
        orr = OrderResult(status="submitted", order_id=1)
        assert orr.perm_id is None

    def test_default_rejection_reason_is_none(self) -> None:
        orr = OrderResult(status="submitted", order_id=1)
        assert orr.rejection_reason is None

    def test_default_gate_result_is_none(self) -> None:
        orr = OrderResult(status="no_action")
        assert orr.gate_result is None

    # ── Immutability ─────────────────────────────────────────────────────

    def test_frozen_status(self) -> None:
        orr = OrderResult(status="submitted", order_id=1)
        with pytest.raises(AttributeError):
            orr.status = "rejected"  # type: ignore[misc]

    def test_frozen_order_id(self) -> None:
        orr = OrderResult(status="submitted", order_id=1)
        with pytest.raises(AttributeError):
            orr.order_id = 2  # type: ignore[misc]

    def test_frozen_perm_id(self) -> None:
        orr = OrderResult(status="submitted", order_id=1)
        with pytest.raises(AttributeError):
            orr.perm_id = 999  # type: ignore[misc]

    def test_frozen_rejection_reason(self) -> None:
        orr = OrderResult(status="rejected", rejection_reason="kill_switch")
        with pytest.raises(AttributeError):
            orr.rejection_reason = "other"  # type: ignore[misc]

    def test_frozen_gate_result(self) -> None:
        gr = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("100"))
        orr = OrderResult(status="submitted", order_id=1, gate_result=gr)
        with pytest.raises(AttributeError):
            orr.gate_result = None  # type: ignore[misc]


# ── VirtualPosition close_reason field (Feature 4.6, Task 1.3) ───────────────


class TestVirtualPositionCloseReason:
    """Verify close_reason field on VirtualPosition frozen dataclass (Req 5.1, 5.2)."""

    @pytest.fixture
    def sample_time(self) -> datetime:
        return datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC)

    def test_default_close_reason_is_none(self, sample_time: datetime) -> None:
        """VirtualPosition without close_reason defaults to None."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
        )
        assert vp.close_reason is None

    def test_close_reason_strategy_exit(self, sample_time: datetime) -> None:
        """close_reason='strategy_exit' is accessible on constructed position."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="FLAT",
            quantity=Decimal("0"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
            close_reason="strategy_exit",
        )
        assert vp.close_reason == "strategy_exit"

    def test_close_reason_kill_switch(self, sample_time: datetime) -> None:
        """close_reason='kill_switch' is stored correctly."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="SPY",
            side="FLAT",
            quantity=Decimal("0"),
            avg_entry_price=Decimal("400"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=2,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("100"),
            close_reason="kill_switch",
        )
        assert vp.close_reason == "kill_switch"

    def test_close_reason_frozen(self, sample_time: datetime) -> None:
        """close_reason cannot be mutated on a frozen dataclass."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="FLAT",
            quantity=Decimal("0"),
            avg_entry_price=Decimal("150"),
            entry_time=sample_time,
            last_update_time=sample_time,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
            close_reason="strategy_exit",
        )
        with pytest.raises(AttributeError):
            vp.close_reason = "kill_switch"  # type: ignore[misc]
