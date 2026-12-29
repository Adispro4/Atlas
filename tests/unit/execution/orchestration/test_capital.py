# Feature: capital-allocation-weight-binding
# Task 1.2: Unit tests for CapitalSummary
# Task 3.4: Unit tests for CapitalAllocator constructor and weight validation
# Task 3.5: Unit tests for _compute_exposure() and update_account_equity()
"""Unit tests for ``src/execution/capital.py``.

Tests are organized by layer:
  - ``TestCapitalSummary``: frozen dataclass construction, immutability, equality.
  - ``TestCapitalAllocatorConstructor``: weight validation, Decimal conversion,
    logging, fail-fast on invalid config.
  - ``TestComputeExposure``: position exposure calculation per strategy.
  - ``TestUpdateAccountEquity``: equity injection, rejection of invalid values.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.core.config import CapitalConfig, SystemConfig
from src.core.errors import ConfigurationError, PrecisionError
from src.execution.orchestration.capital import CapitalAllocator, CapitalSummary
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.orders.risk import GateResult, RiskGate


# ── Helpers ───────────────────────────────────────────────────────────────────

_ZERO = Decimal("0")


def _ts(minute: int = 0) -> datetime:
    """Create a UTC timestamp with a given minute offset for determinism."""
    return datetime(2024, 6, 15, 14, minute, 0, tzinfo=UTC)


def _make_config(weights: dict[str, float] | None = None) -> SystemConfig:
    """Build a minimal ``SystemConfig`` with the given capital weights."""
    if weights is None:
        weights = {"my_sma": 0.4, "my_rsi": 0.3}
    return SystemConfig.model_validate(
        {"capital": {"strategy_weights": weights}},
    )


def _make_config_bypass_pydantic(weights: dict[str, float]) -> SystemConfig:
    """Build a ``SystemConfig`` bypassing Pydantic validators.

    Used for defense-in-depth tests where CapitalConfig's own
    ``@model_validator`` would reject the input (e.g. sum > 1.0)
    before CapitalAllocator sees it.  The allocator's constructor
    has its own validation as a second line of defense.
    """
    capital = CapitalConfig.model_construct(
        allocation_model="weighted",
        strategy_weights=weights,
        reservation_mode="hard",
    )
    base = SystemConfig.model_validate({})
    return base.model_copy(update={"capital": capital})


def _make_allocator(
    weights: dict[str, float] | None = None,
    ledger: VirtualLedger | None = None,
    kill_switch: asyncio.Event | None = None,
) -> CapitalAllocator:
    """Build a ``CapitalAllocator`` with sensible defaults for testing."""
    config = _make_config(weights)
    if ledger is None:
        ledger = VirtualLedger()
    if kill_switch is None:
        kill_switch = asyncio.Event()
    return CapitalAllocator(config=config, ledger=ledger, kill_switch_event=kill_switch)


def _make_position(
    strategy_name: str,
    symbol: str,
    side: str,
    quantity: Decimal,
    avg_entry_price: Decimal,
) -> VirtualPosition:
    """Create a ``VirtualPosition`` with minimal required fields."""
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        entry_time=_ts(0),
        last_update_time=_ts(1),
        perm_id=None,
        unrealized_pnl=_ZERO,
        realized_pnl=_ZERO,
    )


# ══════════════════════════════════════════════════════════════════════════════
# Layer 1 — CapitalSummary
# ══════════════════════════════════════════════════════════════════════════════


class TestCapitalSummary:
    """Tests for the ``CapitalSummary`` frozen dataclass."""

    def test_construction_with_valid_decimal_fields(self) -> None:
        """Valid Decimal fields produce a frozen instance."""
        summary = CapitalSummary(
            strategy_name="my_sma",
            weight=Decimal("0.4"),
            allocated=Decimal("40000"),
            exposure=Decimal("10000"),
            available=Decimal("30000"),
        )
        assert summary.strategy_name == "my_sma"
        assert summary.weight == Decimal("0.4")
        assert summary.allocated == Decimal("40000")
        assert summary.exposure == Decimal("10000")
        assert summary.available == Decimal("30000")

    def test_immutability_raises_frozen_instance_error(self) -> None:
        """Assigning to any field raises ``FrozenInstanceError``."""
        summary = CapitalSummary(
            strategy_name="my_sma",
            weight=Decimal("0.4"),
            allocated=Decimal("40000"),
            exposure=Decimal("10000"),
            available=Decimal("30000"),
        )
        with pytest.raises(FrozenInstanceError):
            summary.strategy_name = "changed"  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            summary.weight = Decimal("0.5")  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            summary.allocated = Decimal("0")  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            summary.exposure = Decimal("0")  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            summary.available = Decimal("0")  # type: ignore[misc]

    def test_monetary_fields_accept_decimal(self) -> None:
        """All monetary fields accept and store ``Decimal`` values."""
        weight = Decimal("0.25")
        allocated = Decimal("25000.5555")
        exposure = Decimal("1234.56")
        available = Decimal("23765.9955")
        summary = CapitalSummary(
            strategy_name="test_strat",
            weight=weight,
            allocated=allocated,
            exposure=exposure,
            available=available,
        )
        assert isinstance(summary.weight, Decimal)
        assert isinstance(summary.allocated, Decimal)
        assert isinstance(summary.exposure, Decimal)
        assert isinstance(summary.available, Decimal)

    def test_strategy_name_stores_valid_string(self) -> None:
        """``strategy_name`` stores a string matching the BaseStrategy name pattern."""
        summary = CapitalSummary(
            strategy_name="my_rsi_v2",
            weight=Decimal("0.1"),
            allocated=Decimal("10000"),
            exposure=_ZERO,
            available=Decimal("10000"),
        )
        assert summary.strategy_name == "my_rsi_v2"

    def test_equality_identical_fields(self) -> None:
        """Two instances with identical fields are equal."""
        kwargs = {
            "strategy_name": "alpha",
            "weight": Decimal("0.3"),
            "allocated": Decimal("30000"),
            "exposure": Decimal("5000"),
            "available": Decimal("25000"),
        }
        assert CapitalSummary(**kwargs) == CapitalSummary(**kwargs)

    def test_inequality_different_fields(self) -> None:
        """Two instances with different fields are not equal."""
        base = {
            "strategy_name": "alpha",
            "weight": Decimal("0.3"),
            "allocated": Decimal("30000"),
            "exposure": Decimal("5000"),
            "available": Decimal("25000"),
        }
        different = {**base, "exposure": Decimal("6000")}
        assert CapitalSummary(**base) != CapitalSummary(**different)


# ══════════════════════════════════════════════════════════════════════════════
# Layer 2 — CapitalAllocator constructor and weight validation
# ══════════════════════════════════════════════════════════════════════════════


class TestCapitalAllocatorConstructor:
    """Tests for ``CapitalAllocator.__init__()`` weight validation and conversion."""

    def test_valid_weights_construction_succeeds(self) -> None:
        """Valid weights dict with sum < 1.0 constructs successfully."""
        allocator = _make_allocator({"my_sma": 0.4, "my_rsi": 0.3})
        assert allocator._weights["my_sma"] == Decimal("0.4")
        assert allocator._weights["my_rsi"] == Decimal("0.3")

    def test_valid_weights_are_decimal_instances(self) -> None:
        """All stored weight values are ``Decimal`` instances (not float)."""
        allocator = _make_allocator({"strat_a": 0.5, "strat_b": 0.25})
        for val in allocator._weights.values():
            assert isinstance(val, Decimal), f"Expected Decimal, got {type(val)}"

    def test_weight_sum_exactly_one_succeeds(self) -> None:
        """Weight sum exactly 1.0 is valid."""
        allocator = _make_allocator({"strat_a": 0.6, "strat_b": 0.4})
        total = sum(allocator._weights.values(), _ZERO)
        assert total == Decimal("1.0")

    def test_weight_sum_exceeds_one_raises_configuration_error(self) -> None:
        """Weight sum > 1.0 raises ``ConfigurationError`` (defense-in-depth)."""
        config = _make_config_bypass_pydantic({"strat_a": 0.6, "strat_b": 0.5})
        with pytest.raises(ConfigurationError, match="exceeds 1.0"):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())

    def test_individual_weight_zero_raises_configuration_error(self) -> None:
        """Weight value 0.0 raises ``ConfigurationError`` identifying the key."""
        with pytest.raises(ConfigurationError, match="strat_a.*> 0.0"):
            _make_allocator({"strat_a": 0.0, "strat_b": 0.3})

    def test_individual_weight_negative_raises_configuration_error(self) -> None:
        """Negative weight raises ``ConfigurationError``."""
        with pytest.raises(ConfigurationError, match="strat_a.*> 0.0"):
            _make_allocator({"strat_a": -0.1, "strat_b": 0.3})

    def test_individual_weight_nan_raises_precision_error(self) -> None:
        """NaN weight raises ``PrecisionError`` from ``to_execution_decimal`` (defense-in-depth)."""
        config = _make_config_bypass_pydantic({"strat_a": float("nan"), "strat_b": 0.3})
        with pytest.raises(PrecisionError, match="NaN"):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())

    def test_individual_weight_inf_raises_precision_error(self) -> None:
        """Inf weight raises ``PrecisionError`` from ``to_execution_decimal`` (defense-in-depth)."""
        config = _make_config_bypass_pydantic({"strat_a": float("inf"), "strat_b": 0.3})
        with pytest.raises(PrecisionError, match="infinite"):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())

    def test_individual_weight_exceeds_one_raises_configuration_error(self) -> None:
        """Weight > 1.0 raises ``ConfigurationError`` (defense-in-depth)."""
        config = _make_config_bypass_pydantic({"strat_a": 1.5})
        with pytest.raises(ConfigurationError, match="strat_a.*<= 1.0"):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())

    def test_invalid_key_uppercase_raises_configuration_error(self) -> None:
        """Uppercase key raises ``ConfigurationError``."""
        with pytest.raises(ConfigurationError, match="Invalid strategy weight key 'BadKey'"):
            _make_allocator({"BadKey": 0.5})

    def test_invalid_key_special_chars_raises_configuration_error(self) -> None:
        """Key with special characters raises ``ConfigurationError``."""
        with pytest.raises(ConfigurationError, match="Invalid strategy weight key"):
            _make_allocator({"my-strat!": 0.5})

    def test_invalid_key_empty_raises_configuration_error(self) -> None:
        """Empty key raises ``ConfigurationError``."""
        with pytest.raises(ConfigurationError, match="Invalid strategy weight key"):
            _make_allocator({"": 0.5})

    def test_invalid_key_too_long_raises_configuration_error(self) -> None:
        """Key exceeding 64 chars raises ``ConfigurationError``."""
        long_key = "a" * 65
        with pytest.raises(ConfigurationError, match="Invalid strategy weight key"):
            _make_allocator({long_key: 0.5})

    def test_key_exactly_64_chars_succeeds(self) -> None:
        """Key of exactly 64 chars is valid."""
        key_64 = "a" * 64
        allocator = _make_allocator({key_64: 0.5})
        assert key_64 in allocator._weights

    def test_empty_weights_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Empty weights dict logs WARNING and constructs successfully."""
        with caplog.at_level(logging.WARNING):
            allocator = _make_allocator({})
        assert len(allocator._weights) == 0
        assert "No strategies have capital allocated" in caplog.text

    def test_partial_allocation_logs_info(self, caplog: pytest.LogCaptureFixture) -> None:
        """Sum < 1.0 logs INFO with unallocated fraction."""
        with caplog.at_level(logging.INFO):
            _make_allocator({"strat_a": 0.4, "strat_b": 0.3})
        assert "Unallocated capital fraction" in caplog.text
        assert "0.3000" in caplog.text

    def test_kill_switch_event_is_mandatory(self) -> None:
        """Constructing without ``kill_switch_event`` raises ``TypeError``."""
        config = _make_config({"strat_a": 0.5})
        ledger = VirtualLedger()
        with pytest.raises(TypeError):
            CapitalAllocator(config=config, ledger=ledger)  # type: ignore[call-arg]

    def test_account_equity_starts_as_none(self) -> None:
        """``_account_equity`` starts as ``None`` after construction."""
        allocator = _make_allocator({"strat_a": 0.5})
        assert allocator._account_equity is None


# ══════════════════════════════════════════════════════════════════════════════
# Layer 2 — _compute_exposure()
# ══════════════════════════════════════════════════════════════════════════════


class TestComputeExposure:
    """Tests for ``CapitalAllocator._compute_exposure()``."""

    def test_no_positions_returns_zero(self) -> None:
        """No positions for strategy returns ``Decimal("0")``."""
        allocator = _make_allocator({"my_sma": 0.5})
        assert allocator._compute_exposure("my_sma") == _ZERO

    def test_one_long_position(self) -> None:
        """One LONG position: ``abs(qty) * avg_price``."""
        ledger = VirtualLedger()
        pos = _make_position("my_sma", "AAPL", "LONG", Decimal("100"), Decimal("150"))
        ledger.restore_position(pos)

        allocator = _make_allocator({"my_sma": 0.5}, ledger=ledger)
        assert allocator._compute_exposure("my_sma") == Decimal("15000")

    def test_one_short_position(self) -> None:
        """One SHORT position: ``abs(qty) * avg_price`` (absolute value)."""
        ledger = VirtualLedger()
        pos = _make_position("my_sma", "TSLA", "SHORT", Decimal("-50"), Decimal("200"))
        ledger.restore_position(pos)

        allocator = _make_allocator({"my_sma": 0.5}, ledger=ledger)
        # abs(-50) * 200 = 10000
        assert allocator._compute_exposure("my_sma") == Decimal("10000")

    def test_flat_position_excluded(self) -> None:
        """FLAT positions are excluded from the sum."""
        ledger = VirtualLedger()
        pos = _make_position("my_sma", "AAPL", "FLAT", _ZERO, _ZERO)
        ledger.restore_position(pos)

        allocator = _make_allocator({"my_sma": 0.5}, ledger=ledger)
        assert allocator._compute_exposure("my_sma") == _ZERO

    def test_multiple_symbols_summed(self) -> None:
        """Multiple symbols for same strategy are summed."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("100"), Decimal("150")))
        ledger.restore_position(_make_position("my_sma", "MSFT", "LONG", Decimal("50"), Decimal("400")))

        allocator = _make_allocator({"my_sma": 0.5}, ledger=ledger)
        # 100*150 + 50*400 = 15000 + 20000 = 35000
        assert allocator._compute_exposure("my_sma") == Decimal("35000")

    def test_only_counts_requested_strategy(self) -> None:
        """Positions from other strategies are not included."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("100"), Decimal("150")))
        ledger.restore_position(_make_position("my_rsi", "AAPL", "LONG", Decimal("200"), Decimal("150")))

        allocator = _make_allocator({"my_sma": 0.4, "my_rsi": 0.3}, ledger=ledger)
        # Only my_sma's positions: 100 * 150 = 15000
        assert allocator._compute_exposure("my_sma") == Decimal("15000")
        # Only my_rsi's positions: 200 * 150 = 30000
        assert allocator._compute_exposure("my_rsi") == Decimal("30000")


# ══════════════════════════════════════════════════════════════════════════════
# Layer 2 — update_account_equity()
# ══════════════════════════════════════════════════════════════════════════════


class TestUpdateAccountEquity:
    """Tests for ``CapitalAllocator.update_account_equity()``."""

    def test_valid_equity_updates_stored_value(self) -> None:
        """Valid Decimal equity updates ``_account_equity``."""
        allocator = _make_allocator({"strat_a": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        assert allocator._account_equity == Decimal("100000")

    def test_valid_equity_logs_info(self, caplog: pytest.LogCaptureFixture) -> None:
        """Valid update logs INFO with previous and new values."""
        allocator = _make_allocator({"strat_a": 0.5})
        with caplog.at_level(logging.INFO):
            allocator.update_account_equity(Decimal("100000"))
        assert "Account equity updated" in caplog.text
        assert "None" in caplog.text  # previous value
        assert "100000" in caplog.text  # new value

    def test_zero_equity_rejected_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Zero equity is rejected, previous equity retained."""
        allocator = _make_allocator({"strat_a": 0.5})
        allocator.update_account_equity(Decimal("50000"))
        with caplog.at_level(logging.WARNING):
            allocator.update_account_equity(_ZERO)
        assert allocator._account_equity == Decimal("50000")
        assert "Rejected invalid account equity update" in caplog.text

    def test_negative_equity_rejected_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Negative equity is rejected, previous equity retained."""
        allocator = _make_allocator({"strat_a": 0.5})
        allocator.update_account_equity(Decimal("50000"))
        with caplog.at_level(logging.WARNING):
            allocator.update_account_equity(Decimal("-100"))
        assert allocator._account_equity == Decimal("50000")
        assert "Rejected invalid account equity update" in caplog.text

    def test_nan_equity_rejected_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """NaN equity is rejected, previous equity retained."""
        allocator = _make_allocator({"strat_a": 0.5})
        allocator.update_account_equity(Decimal("50000"))
        with caplog.at_level(logging.WARNING):
            allocator.update_account_equity(Decimal("NaN"))
        assert allocator._account_equity == Decimal("50000")

    def test_infinity_equity_rejected_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Infinity equity is rejected, previous equity retained."""
        allocator = _make_allocator({"strat_a": 0.5})
        allocator.update_account_equity(Decimal("50000"))
        with caplog.at_level(logging.WARNING):
            allocator.update_account_equity(Decimal("Infinity"))
        assert allocator._account_equity == Decimal("50000")

    def test_first_call_logs_none_as_previous(self, caplog: pytest.LogCaptureFixture) -> None:
        """First valid call logs ``None`` as the previous equity value."""
        allocator = _make_allocator({"strat_a": 0.5})
        with caplog.at_level(logging.INFO):
            allocator.update_account_equity(Decimal("100000"))
        assert "None -> 100000" in caplog.text

    def test_second_call_logs_prior_equity(self, caplog: pytest.LogCaptureFixture) -> None:
        """Second valid call logs the prior equity as previous value."""
        allocator = _make_allocator({"strat_a": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        with caplog.at_level(logging.INFO):
            allocator.update_account_equity(Decimal("105000"))
        assert "100000 -> 105000" in caplog.text


# ══════════════════════════════════════════════════════════════════════════════
# Layer 3 — check() (Gate 7 protocol)
# ══════════════════════════════════════════════════════════════════════════════


class TestCheck:
    """Tests for ``CapitalAllocator.check()`` — Gate 7 capital reservation."""

    def test_returns_true_when_sufficient_capital(self) -> None:
        """Available capital exceeds notional → True."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        # allocated = 50000, exposure = 0, available = 50000
        assert allocator.check("my_sma", Decimal("30000")) is True

    def test_returns_false_when_insufficient_capital(self) -> None:
        """Available capital less than notional → False."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        # allocated = 50000, available = 50000
        assert allocator.check("my_sma", Decimal("60000")) is False

    def test_returns_true_for_zero_notional(self) -> None:
        """Zero notional always returns True."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        assert allocator.check("my_sma", _ZERO) is True

    def test_returns_true_for_negative_notional(self) -> None:
        """Negative notional returns True (non-consuming shortcut)."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        assert allocator.check("my_sma", Decimal("-100")) is True

    def test_returns_false_for_unknown_strategy(self, caplog: pytest.LogCaptureFixture) -> None:
        """Unknown strategy with positive notional → False, logs WARNING at [ORDER.MGMT]."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        with caplog.at_level(logging.WARNING):
            result = allocator.check("unknown_strat", Decimal("1000"))
        assert result is False
        assert "unknown strategy" in caplog.text.lower()
        assert any(r.domain == "[ORDER.MGMT]" for r in caplog.records if hasattr(r, "domain"))

    def test_returns_false_when_equity_is_none(self, caplog: pytest.LogCaptureFixture) -> None:
        """Equity not set → False for any positive notional, logs WARNING at [STRATEGY.EXEC]."""
        allocator = _make_allocator({"my_sma": 0.5})
        # equity is None by default
        with caplog.at_level(logging.WARNING):
            result = allocator.check("my_sma", Decimal("1000"))
        assert result is False
        assert "equity unavailable" in caplog.text.lower()
        assert any(r.domain == "[STRATEGY.EXEC]" for r in caplog.records if hasattr(r, "domain"))

    def test_returns_false_when_kill_switch_set(self, caplog: pytest.LogCaptureFixture) -> None:
        """Kill switch active → False even with ample capital, logs WARNING at [ORDER.MGMT]."""
        kill_switch = asyncio.Event()
        kill_switch.set()
        allocator = _make_allocator({"my_sma": 0.5}, kill_switch=kill_switch)
        allocator.update_account_equity(Decimal("100000"))
        with caplog.at_level(logging.WARNING):
            result = allocator.check("my_sma", Decimal("1000"))
        assert result is False
        assert "kill switch" in caplog.text.lower()
        assert any(r.domain == "[ORDER.MGMT]" for r in caplog.records if hasattr(r, "domain"))

    def test_kill_switch_overrides_zero_notional(self) -> None:
        """Kill switch set returns False even for zero notional (kill switch is checked first)."""
        kill_switch = asyncio.Event()
        kill_switch.set()
        allocator = _make_allocator({"my_sma": 0.5}, kill_switch=kill_switch)
        allocator.update_account_equity(Decimal("100000"))
        assert allocator.check("my_sma", _ZERO) is False

    def test_cross_strategy_isolation(self) -> None:
        """Strategy A's positions don't affect strategy B's check."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("200"), Decimal("150")))
        allocator = _make_allocator({"my_sma": 0.5, "my_rsi": 0.3}, ledger=ledger)
        allocator.update_account_equity(Decimal("100000"))
        # my_sma: allocated=50000, exposure=30000, available=20000
        # my_rsi: allocated=30000, exposure=0, available=30000
        assert allocator.check("my_rsi", Decimal("25000")) is True
        assert allocator.check("my_sma", Decimal("25000")) is False

    def test_exact_boundary_available_equals_notional(self) -> None:
        """Available == notional returns True (>= comparison)."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        # allocated = 50000, exposure = 0, available = 50000
        assert allocator.check("my_sma", Decimal("50000")) is True

    def test_correctly_computes_available(self) -> None:
        """check() correctly computes available as equity * weight - exposure."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("100"), Decimal("150")))
        allocator = _make_allocator({"my_sma": 0.4}, ledger=ledger)
        allocator.update_account_equity(Decimal("100000"))
        # allocated = 40000, exposure = 15000, available = 25000
        assert allocator.check("my_sma", Decimal("25000")) is True
        assert allocator.check("my_sma", Decimal("25001")) is False


# ══════════════════════════════════════════════════════════════════════════════
# Layer 3 — validate_activation()
# ══════════════════════════════════════════════════════════════════════════════


class TestValidateActivation:
    """Tests for ``CapitalAllocator.validate_activation()``."""

    def test_succeeds_with_weight_equity_and_zero_exposure(self) -> None:
        """Strategy with weight, equity set, and zero exposure → succeeds."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        allocator.validate_activation("my_sma")  # no exception

    def test_raises_for_missing_weight(self) -> None:
        """Missing weight raises ConfigurationError with 'no capital weight'."""
        allocator = _make_allocator({"my_sma": 0.5})
        allocator.update_account_equity(Decimal("100000"))
        with pytest.raises(ConfigurationError, match="no capital weight"):
            allocator.validate_activation("unknown_strat")

    def test_raises_when_equity_is_none(self) -> None:
        """Equity None raises ConfigurationError with 'equity not yet available'."""
        allocator = _make_allocator({"my_sma": 0.5})
        with pytest.raises(ConfigurationError, match="equity not yet available"):
            allocator.validate_activation("my_sma")

    def test_over_allocated_strategy_activates_with_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """It must stay able to reduce what it holds. The risk gate blocks new entries."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("500"), Decimal("150")))
        allocator = _make_allocator({"my_sma": 0.5}, ledger=ledger)
        allocator.update_account_equity(Decimal("100000"))
        allocator.validate_activation("my_sma")
        assert "exposure=75000, allocated=50000" in caplog.text

    def test_exposure_counts_positions_at_their_current_value(self) -> None:
        """Otherwise a gain would let a strategy buy more than its share, and a loss would lock it."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("100"), Decimal("100")))
        ledger.restore_position(_make_position("my_sma", "MSFT", "SHORT", Decimal("-100"), Decimal("100")))
        ledger.mark_to_market({"AAPL": Decimal("120"), "MSFT": Decimal("130")}.get)
        allocator = _make_allocator({"my_sma": 1.0}, ledger=ledger)
        allocator.update_account_equity(Decimal("100000"))
        assert allocator.get_capital_summary("my_sma").available == Decimal("75000")

    def test_ordered_validation_weight_before_equity(self) -> None:
        """When both weight missing AND equity None, error is about missing weight (first check)."""
        allocator = _make_allocator({"my_sma": 0.5})
        # equity is None, and "unknown" has no weight
        with pytest.raises(ConfigurationError, match="no capital weight"):
            allocator.validate_activation("unknown")


# ══════════════════════════════════════════════════════════════════════════════
# Layer 3 — get_capital_summary(), get_all_summaries(), log_orphaned_weights()
# ══════════════════════════════════════════════════════════════════════════════


class TestCapitalSummaryMethods:
    """Tests for visibility methods on ``CapitalAllocator``."""

    def test_get_capital_summary_returns_correct_values(self) -> None:
        """get_capital_summary() returns CapitalSummary with expected field values."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("100"), Decimal("150")))
        allocator = _make_allocator({"my_sma": 0.4}, ledger=ledger)
        allocator.update_account_equity(Decimal("100000"))

        summary = allocator.get_capital_summary("my_sma")
        assert summary.strategy_name == "my_sma"
        assert summary.weight == Decimal("0.4")
        assert summary.allocated == Decimal("40000")
        assert summary.exposure == Decimal("15000")
        assert summary.available == Decimal("25000")

    def test_get_capital_summary_equity_none(self) -> None:
        """When equity is None, allocated=0 and available=0."""
        allocator = _make_allocator({"my_sma": 0.4})
        summary = allocator.get_capital_summary("my_sma")
        assert summary.allocated == _ZERO
        assert summary.available == _ZERO

    def test_get_capital_summary_raises_key_error_for_unknown(self) -> None:
        """get_capital_summary() raises KeyError for unknown strategy."""
        allocator = _make_allocator({"my_sma": 0.4})
        with pytest.raises(KeyError, match="unknown"):
            allocator.get_capital_summary("unknown")

    def test_get_capital_summary_available_floored_at_zero(self) -> None:
        """available is floored at Decimal('0') when exposure > allocated."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("500"), Decimal("150")))
        allocator = _make_allocator({"my_sma": 0.5}, ledger=ledger)
        allocator.update_account_equity(Decimal("100000"))
        # allocated = 50000, exposure = 75000 → available floored at 0
        summary = allocator.get_capital_summary("my_sma")
        assert summary.available == _ZERO

    def test_get_all_summaries_returns_one_per_weight(self) -> None:
        """get_all_summaries() returns one entry per configured weight key."""
        allocator = _make_allocator({"my_sma": 0.4, "my_rsi": 0.3})
        allocator.update_account_equity(Decimal("100000"))
        summaries = allocator.get_all_summaries()
        assert set(summaries.keys()) == {"my_sma", "my_rsi"}
        assert isinstance(summaries["my_sma"], CapitalSummary)
        assert isinstance(summaries["my_rsi"], CapitalSummary)

    def test_get_all_summaries_empty_weights(self) -> None:
        """get_all_summaries() with empty weights → empty dict."""
        allocator = _make_allocator({})
        assert allocator.get_all_summaries() == {}

    def test_log_orphaned_weights_warns_for_unmatched(self, caplog: pytest.LogCaptureFixture) -> None:
        """Weight keys not in active strategies set → WARNING logged."""
        allocator = _make_allocator({"my_sma": 0.4, "my_rsi": 0.3})
        with caplog.at_level(logging.WARNING):
            allocator.log_orphaned_weights({"my_sma"})
        assert "my_rsi" in caplog.text
        assert "no matching active strategy" in caplog.text

    def test_log_orphaned_weights_no_warnings_when_all_matched(self, caplog: pytest.LogCaptureFixture) -> None:
        """All weight keys have active strategies → no warnings."""
        allocator = _make_allocator({"my_sma": 0.4, "my_rsi": 0.3})
        with caplog.at_level(logging.WARNING):
            allocator.log_orphaned_weights({"my_sma", "my_rsi"})
        orphan_warnings = [r for r in caplog.records if "no matching active strategy" in r.message]
        assert len(orphan_warnings) == 0

    def test_restart_idempotence_with_rehydrated_positions(self) -> None:
        """Construct with rehydrated positions, set equity → summary reflects exposure."""
        ledger = VirtualLedger()
        ledger.restore_position(_make_position("my_sma", "AAPL", "LONG", Decimal("100"), Decimal("150")))
        allocator = _make_allocator({"my_sma": 0.4}, ledger=ledger)
        allocator.update_account_equity(Decimal("100000"))
        summary = allocator.get_capital_summary("my_sma")
        assert summary.exposure == Decimal("15000")
        assert summary.allocated == Decimal("40000")
        assert summary.available == Decimal("25000")


# ══════════════════════════════════════════════════════════════════════════════
# Layer 3 — RiskGate integration test (Gate 7 rejection path)
# ══════════════════════════════════════════════════════════════════════════════


class TestRiskGateCapitalIntegration:
    """Integration test: RiskGate with injected CapitalAllocator for Gate 7."""

    def _make_gate_with_allocator(
        self,
        *,
        weights: dict[str, float],
        equity: Decimal | None = None,
        ledger: VirtualLedger | None = None,
    ) -> tuple[RiskGate, CapitalAllocator]:
        """Build a RiskGate with a real CapitalAllocator as capital_checker."""
        config = _make_config(weights)
        if ledger is None:
            ledger = VirtualLedger()
        kill_switch = asyncio.Event()
        allocator = CapitalAllocator(
            config=config,
            ledger=ledger,
            kill_switch_event=kill_switch,
        )
        if equity is not None:
            allocator.update_account_equity(equity)

        gate = RiskGate(
            config=config,
            kill_switch_event=kill_switch,
            capital_checker=allocator,
        )
        return gate, allocator

    def _evaluate_gate(
        self,
        gate: RiskGate,
        strategy_name: str = "my_sma",
        quantity: Decimal = Decimal("100"),
        last_price: Decimal = Decimal("150"),
    ) -> GateResult:
        """Run the gate pipeline with minimal required parameters.

        Uses ``now_utc`` and ``bar_close_time`` set 1 second apart to
        ensure signal freshness (Gate 4) passes.  ``allow_outside_rth``
        bypasses Gate 2.
        """
        from src.execution.orders.risk import BracketPolicy

        now = datetime.now(UTC)
        bar_close = now - timedelta(seconds=1)
        return gate.evaluate(
            strategy_name=strategy_name,
            symbol="AAPL",
            action="BUY",
            quantity=quantity,
            limit_price=last_price,
            last_price=last_price,
            bar_close_time=bar_close,
            timeframe="5 mins",
            bracket_policy=BracketPolicy.MANDATORY,
            stop_loss_price=Decimal("140"),
            take_profit_price=Decimal("160"),
            is_exit_order=False,
            allow_outside_rth=True,
            now_utc=now,
        )

    def test_gate_7_rejects_insufficient_capital(self) -> None:
        """Gate 7 rejects when capital is insufficient."""
        gate, _ = self._make_gate_with_allocator(
            weights={"my_sma": 0.1},
            equity=Decimal("100000"),
        )
        # allocated = 10000, notional = 100 * 150 = 15000 → insufficient
        result = self._evaluate_gate(gate, quantity=Decimal("100"), last_price=Decimal("150"))
        assert result.outcome == "rejected"
        assert result.gate_number == 7
        assert result.rejection_reason == "insufficient_capital"

    def test_gate_7_passes_sufficient_capital(self) -> None:
        """Gate 7 passes when capital is sufficient."""
        gate, _ = self._make_gate_with_allocator(
            weights={"my_sma": 0.5},
            equity=Decimal("100000"),
        )
        # allocated = 50000, notional = 10 * 150 = 1500 → sufficient
        result = self._evaluate_gate(gate, quantity=Decimal("10"), last_price=Decimal("150"))
        # Should pass Gate 7 (may pass or fail later gates, but gate_number != 7)
        assert result.gate_number != 7 or result.outcome != "rejected"
