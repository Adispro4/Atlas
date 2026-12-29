"""Unit tests for ``src.execution._position_utils`` (Feature 9.2, Task 1.4).

Tests cover the three extracted utility functions and the
``DEFAULT_IDENTITY_SUFFIX`` constant.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.state._position_utils import (
    DEFAULT_IDENTITY_SUFFIX,
    build_contract_identity,
    compute_net_virtual_positions,
    validate_position_event,
)


# ── Helpers ──────────────────────────────────────────────────────────────────

_NOW = datetime.now(UTC)


def _make_position(
    strategy_name: str,
    symbol: str,
    quantity: Decimal,
    *,
    side: str = "LONG",
    avg_entry_price: Decimal = Decimal("100"),
) -> VirtualPosition:
    """Create a minimal ``VirtualPosition`` for testing."""
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        entry_time=_NOW,
        last_update_time=_NOW,
        perm_id=None,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
    )


def _valid_event(
    symbol: str = "AAPL",
    position: int | float = 100,
    avg_cost: float = 150.0,
) -> dict:
    """Build a minimal valid position event dict."""
    return {
        "contract": {
            "symbol": symbol,
            "secType": "STK",
            "exchange": "SMART",
            "currency": "USD",
        },
        "position": position,
        "avg_cost": avg_cost,
    }


# ── validate_position_event ─────────────────────────────────────────────────


class TestValidatePositionEvent:
    """Tests for ``validate_position_event()``."""

    def test_accepts_valid_event(self) -> None:
        assert validate_position_event(_valid_event()) is True

    def test_rejects_missing_contract(self) -> None:
        event = {"position": 100, "avg_cost": 150.0}
        assert validate_position_event(event) is False

    def test_rejects_contract_not_dict(self) -> None:
        event = {"contract": "AAPL", "position": 100, "avg_cost": 150.0}
        assert validate_position_event(event) is False

    def test_rejects_contract_missing_symbol(self) -> None:
        event = _valid_event()
        del event["contract"]["symbol"]
        assert validate_position_event(event) is False

    def test_rejects_contract_missing_sec_type(self) -> None:
        event = _valid_event()
        del event["contract"]["secType"]
        assert validate_position_event(event) is False

    def test_rejects_contract_key_non_string(self) -> None:
        event = _valid_event()
        event["contract"]["symbol"] = 123
        assert validate_position_event(event) is False

    def test_rejects_non_numeric_position(self) -> None:
        event = _valid_event()
        event["position"] = "one hundred"
        assert validate_position_event(event) is False

    def test_rejects_missing_position(self) -> None:
        event = _valid_event()
        del event["position"]
        assert validate_position_event(event) is False

    def test_rejects_non_numeric_avg_cost(self) -> None:
        event = _valid_event()
        event["avg_cost"] = None
        assert validate_position_event(event) is False

    def test_rejects_missing_avg_cost(self) -> None:
        event = _valid_event()
        del event["avg_cost"]
        assert validate_position_event(event) is False

    def test_accepts_zero_position(self) -> None:
        """Zero is a valid numeric position (flat)."""
        assert validate_position_event(_valid_event(position=0)) is True

    def test_accepts_float_position(self) -> None:
        assert validate_position_event(_valid_event(position=50.5)) is True

    def test_accepts_negative_position(self) -> None:
        assert validate_position_event(_valid_event(position=-100)) is True


# ── build_contract_identity ──────────────────────────────────────────────────


class TestBuildContractIdentity:
    """Tests for ``build_contract_identity()``."""

    def test_extracts_correct_tuple(self) -> None:
        contract = {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"}
        assert build_contract_identity(contract) == ("AAPL", "STK", "SMART", "USD")

    def test_missing_keys_default_to_empty_string(self) -> None:
        assert build_contract_identity({}) == ("", "", "", "")

    def test_partial_keys(self) -> None:
        contract = {"symbol": "MSFT", "currency": "USD"}
        assert build_contract_identity(contract) == ("MSFT", "", "", "USD")


# ── compute_net_virtual_positions ────────────────────────────────────────────


class TestComputeNetVirtualPositions:
    """Tests for ``compute_net_virtual_positions()``."""

    def test_single_strategy_net_equals_position(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("strat_a", "AAPL", Decimal("100")))
        result = compute_net_virtual_positions(ledger)
        expected_key = ("AAPL", *DEFAULT_IDENTITY_SUFFIX)
        assert result[expected_key] == Decimal("100")

    def test_multi_strategy_opposing_nets_correctly(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("strat_a", "AAPL", Decimal("100")))
        ledger.restore_position(_make_position("strat_b", "AAPL", Decimal("-50"), side="SHORT"))
        result = compute_net_virtual_positions(ledger)
        expected_key = ("AAPL", *DEFAULT_IDENTITY_SUFFIX)
        assert result[expected_key] == Decimal("50")

    def test_uses_decimal_arithmetic(self) -> None:
        """Verify result values are Decimal, not float."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("strat_a", "AAPL", Decimal("100")))
        result = compute_net_virtual_positions(ledger)
        for value in result.values():
            assert isinstance(value, Decimal)

    def test_with_physical_identity_map_override(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("strat_a", "AAPL", Decimal("100")))
        identity_map = {"AAPL": ("AAPL", "STK", "NYSE", "USD")}
        result = compute_net_virtual_positions(ledger, identity_map)
        assert ("AAPL", "STK", "NYSE", "USD") in result
        assert result[("AAPL", "STK", "NYSE", "USD")] == Decimal("100")

    def test_without_physical_identity_map_falls_back(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("strat_a", "AAPL", Decimal("100")))
        result = compute_net_virtual_positions(ledger, None)
        expected_key = ("AAPL", *DEFAULT_IDENTITY_SUFFIX)
        assert expected_key in result
        assert result[expected_key] == Decimal("100")

    def test_empty_ledger(self) -> None:
        ledger = VirtualLedger()
        result = compute_net_virtual_positions(ledger)
        assert result == {}

    def test_multiple_symbols(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("strat_a", "AAPL", Decimal("100")))
        ledger.restore_position(_make_position("strat_a", "MSFT", Decimal("50")))
        result = compute_net_virtual_positions(ledger)
        assert len(result) == 2
        assert result[("AAPL", *DEFAULT_IDENTITY_SUFFIX)] == Decimal("100")
        assert result[("MSFT", *DEFAULT_IDENTITY_SUFFIX)] == Decimal("50")


# ── DEFAULT_IDENTITY_SUFFIX ──────────────────────────────────────────────────


class TestDefaultIdentitySuffix:
    """Verify the exported constant."""

    def test_value(self) -> None:
        assert DEFAULT_IDENTITY_SUFFIX == ("STK", "SMART", "USD")

    def test_is_tuple(self) -> None:
        assert isinstance(DEFAULT_IDENTITY_SUFFIX, tuple)
        assert len(DEFAULT_IDENTITY_SUFFIX) == 3
