# Feature: capital-allocation-weight-binding, Property 1: Capital Arithmetic Invariant with Per-Strategy Isolation
# Feature: capital-allocation-weight-binding, Property 2: Gate 7 Boolean Correctness
# Feature: capital-allocation-weight-binding, Property 3: Weight Validation Rejects Invalid Configurations
# Feature: capital-allocation-weight-binding, Property 4: Decimal Type Invariant
# Feature: capital-allocation-weight-binding, Property 5: Kill Switch Overrides All Capital Checks
# Feature: capital-allocation-weight-binding, Property 6: Activation Gate Ordered Validation
# Feature: capital-allocation-weight-binding, Property 7: Invalid Equity Update Preserves Previous Value
"""Property-based tests for ``CapitalAllocator`` correctness invariants.

Uses Hypothesis to generate random configurations, positions, and equity
values, verifying that the CapitalAllocator maintains its core correctness
properties under arbitrary valid input.

Properties tested:
  1. Capital Arithmetic Invariant with Per-Strategy Isolation
  2. Gate 7 Boolean Correctness
  3. Weight Validation Rejects Invalid Configurations
  4. Decimal Type Invariant
  5. Kill Switch Overrides All Capital Checks
  6. Activation Gate Ordered Validation
  7. Invalid Equity Update Preserves Previous Value
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import CapitalConfig, SystemConfig
from src.core.errors import ConfigurationError, PrecisionError
from src.execution.orchestration.capital import CapitalAllocator
from src.execution.orders.execution import VirtualLedger, VirtualPosition


# ── Shared constants ──────────────────────────────────────────────────────────

_ZERO = Decimal("0")
_ONE = Decimal("1")
_BASE_TS = datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC)
_BASE_TS2 = datetime(2024, 6, 15, 14, 1, 0, tzinfo=UTC)


# ── Hypothesis strategies ─────────────────────────────────────────────────────


def _valid_name() -> st.SearchStrategy[str]:
    """Generate a valid strategy name matching ^[a-z][a-z0-9_]*$, 1-20 chars."""
    return st.from_regex(r"^[a-z][a-z0-9_]{0,19}$", fullmatch=True)


def _positive_decimal(min_val: int = 1, max_val: int = 1_000_000) -> st.SearchStrategy[Decimal]:
    """Generate a positive Decimal suitable for prices and equity."""
    return st.integers(min_value=min_val, max_value=max_val).map(Decimal)


def _weight_value() -> st.SearchStrategy[float]:
    """Generate a valid weight float in (0.0, 1.0]."""
    return st.floats(min_value=0.01, max_value=1.0, allow_nan=False, allow_infinity=False)


@st.composite
def _valid_weights_dict(draw: st.DrawFn) -> dict[str, float]:
    """Generate a valid strategy_weights dict: 1-5 strategies, sum <= 1.0."""
    n = draw(st.integers(min_value=1, max_value=5))
    names = draw(st.lists(_valid_name(), min_size=n, max_size=n, unique=True))
    # Generate weights that sum to <= 1.0
    raw = [draw(st.floats(min_value=0.01, max_value=0.5, allow_nan=False, allow_infinity=False)) for _ in names]
    total = sum(raw)
    if total > 1.0:
        raw = [w / (total + 0.01) for w in raw]
    return dict(zip(names, raw, strict=True))


@st.composite
def _position_for_strategy(draw: st.DrawFn, strategy_name: str) -> VirtualPosition:
    """Generate a VirtualPosition for a given strategy."""
    side = draw(st.sampled_from(["LONG", "SHORT"]))
    qty_abs = draw(st.integers(min_value=1, max_value=1000))
    qty = Decimal(qty_abs) if side == "LONG" else Decimal(-qty_abs)
    price = draw(_positive_decimal(1, 10000))
    symbol = draw(st.sampled_from(["AAPL", "MSFT", "TSLA", "GOOG", "AMZN"]))
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=qty,
        avg_entry_price=price,
        entry_time=_BASE_TS,
        last_update_time=_BASE_TS2,
        perm_id=None,
        unrealized_pnl=_ZERO,
        realized_pnl=_ZERO,
    )


def _make_config(weights: dict[str, float]) -> SystemConfig:
    """Build a SystemConfig with the given capital weights."""
    return SystemConfig.model_validate(
        {"capital": {"strategy_weights": weights}},
    )


def _make_config_bypass_pydantic(weights: dict[str, float]) -> SystemConfig:
    """Build a SystemConfig bypassing Pydantic validators for invalid weights."""
    capital = CapitalConfig.model_construct(
        allocation_model="weighted",
        strategy_weights=weights,
        reservation_mode="hard",
    )
    base = SystemConfig.model_validate({})
    return base.model_copy(update={"capital": capital})


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Capital Arithmetic Invariant with Per-Strategy Isolation
# Validates: Requirements 1.1, 3.1, 3.2, 7.2
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty1CapitalArithmeticInvariant:
    """For any valid config, equity, and positions, CapitalSummary fields satisfy arithmetic identities."""

    @settings(max_examples=100)
    @given(
        weights=_valid_weights_dict(),
        equity=_positive_decimal(1000, 1_000_000),
    )
    def test_arithmetic_invariant_no_positions(self, weights: dict[str, float], equity: Decimal) -> None:
        """With zero positions, allocated = equity * weight and available = allocated."""
        config = _make_config(weights)
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        allocator.update_account_equity(equity)

        for name in weights:
            summary = allocator.get_capital_summary(name)
            expected_allocated = equity * summary.weight
            assert summary.allocated == expected_allocated
            assert summary.exposure == _ZERO
            assert summary.available == expected_allocated

    @settings(max_examples=100)
    @given(
        weights=_valid_weights_dict(),
        equity=_positive_decimal(10000, 1_000_000),
        data=st.data(),
    )
    def test_arithmetic_invariant_with_positions(
        self,
        weights: dict[str, float],
        equity: Decimal,
        data: st.DataObject,
    ) -> None:
        """With positions, summary fields satisfy the arithmetic identities per strategy."""
        config = _make_config(weights)
        ledger = VirtualLedger()

        # Generate 0-3 positions per strategy
        for name in weights:
            n_pos = data.draw(st.integers(min_value=0, max_value=3), label=f"{name}_n_pos")
            for _ in range(n_pos):
                pos = data.draw(_position_for_strategy(name), label=f"{name}_pos")
                ledger.restore_position(pos)

        allocator = CapitalAllocator(config=config, ledger=ledger, kill_switch_event=asyncio.Event())
        allocator.update_account_equity(equity)

        for name in weights:
            summary = allocator.get_capital_summary(name)
            expected_allocated = equity * summary.weight

            # Compute expected exposure independently
            all_pos = ledger.get_all_positions()
            strat_positions = all_pos.get(name, {})
            expected_exposure = sum(
                (abs(p.quantity) * p.avg_entry_price for p in strat_positions.values() if p.side != "FLAT"),
                _ZERO,
            )

            assert summary.allocated == expected_allocated
            assert summary.exposure == expected_exposure
            assert summary.available == max(expected_allocated - expected_exposure, _ZERO)


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: Gate 7 Boolean Correctness
# Validates: Requirements 4.2, 4.5, 4.6, 4.7, 3.3, 3.4
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty2Gate7BooleanCorrectness:
    """check() returns True iff available >= notional, with correct edge cases."""

    @settings(max_examples=100)
    @given(
        weights=_valid_weights_dict(),
        equity=_positive_decimal(10000, 1_000_000),
        notional=_positive_decimal(1, 100000),
        data=st.data(),
    )
    def test_check_matches_arithmetic(
        self,
        weights: dict[str, float],
        equity: Decimal,
        notional: Decimal,
        data: st.DataObject,
    ) -> None:
        """For known strategies with equity set, check() == (available >= notional)."""
        config = _make_config(weights)
        ledger = VirtualLedger()

        name = data.draw(st.sampled_from(sorted(weights.keys())), label="strategy")
        n_pos = data.draw(st.integers(min_value=0, max_value=2), label="n_pos")
        for _ in range(n_pos):
            pos = data.draw(_position_for_strategy(name), label="pos")
            ledger.restore_position(pos)

        allocator = CapitalAllocator(config=config, ledger=ledger, kill_switch_event=asyncio.Event())
        allocator.update_account_equity(equity)

        summary = allocator.get_capital_summary(name)
        expected = summary.available >= notional
        assert allocator.check(name, notional) is expected

    @settings(max_examples=50)
    @given(
        weights=_valid_weights_dict(),
        notional=st.one_of(
            st.just(_ZERO),
            st.integers(min_value=-10000, max_value=-1).map(Decimal),
        ),
    )
    def test_zero_or_negative_notional_always_true(
        self,
        weights: dict[str, float],
        notional: Decimal,
    ) -> None:
        """Zero or negative notional always returns True (non-consuming)."""
        config = _make_config(weights)
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        allocator.update_account_equity(Decimal("100000"))
        name = sorted(weights.keys())[0]
        assert allocator.check(name, notional) is True

    @settings(max_examples=50)
    @given(notional=_positive_decimal(1, 100000))
    def test_unknown_strategy_always_false(self, notional: Decimal) -> None:
        """Unknown strategy with positive notional always returns False."""
        config = _make_config({"real_strat": 0.5})
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        allocator.update_account_equity(Decimal("100000"))
        assert allocator.check("nonexistent", notional) is False

    @settings(max_examples=50)
    @given(notional=_positive_decimal(1, 100000))
    def test_none_equity_always_false(self, notional: Decimal) -> None:
        """Equity not set → always False for positive notional."""
        config = _make_config({"real_strat": 0.5})
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        # equity remains None
        assert allocator.check("real_strat", notional) is False


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Weight Validation Rejects Invalid Configurations
# Validates: Requirements 1.6, 1.7, 2.1, 2.4, 2.5
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty3WeightValidation:
    """Invalid weight dicts raise errors; valid ones construct successfully."""

    @settings(max_examples=100)
    @given(weights=_valid_weights_dict())
    def test_valid_weights_always_succeed(self, weights: dict[str, float]) -> None:
        """Any valid weights dict (finite, (0, 1], sum <= 1.0, pattern-matching keys) → construction succeeds."""
        config = _make_config(weights)
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        assert len(allocator._weights) == len(weights)

    @settings(max_examples=50)
    @given(
        valid_weights=_valid_weights_dict(),
        bad_value=st.sampled_from([0.0, -0.5, -1.0]),
    )
    def test_zero_or_negative_weight_rejected(
        self,
        valid_weights: dict[str, float],
        bad_value: float,
    ) -> None:
        """Any weight <= 0.0 raises ConfigurationError."""
        bad_key = sorted(valid_weights.keys())[0]
        bad_weights = {**valid_weights, bad_key: bad_value}
        config = _make_config_bypass_pydantic(bad_weights)
        with pytest.raises(ConfigurationError):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())

    @settings(max_examples=50)
    @given(valid_weights=_valid_weights_dict())
    def test_weight_exceeding_one_rejected(self, valid_weights: dict[str, float]) -> None:
        """Any individual weight > 1.0 raises ConfigurationError."""
        bad_key = sorted(valid_weights.keys())[0]
        bad_weights = {**valid_weights, bad_key: 1.5}
        config = _make_config_bypass_pydantic(bad_weights)
        with pytest.raises(ConfigurationError):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())

    @settings(max_examples=30)
    @given(
        valid_weights=_valid_weights_dict(),
        bad_val=st.sampled_from([float("nan"), float("inf"), float("-inf")]),
    )
    def test_nan_inf_weight_rejected(self, valid_weights: dict[str, float], bad_val: float) -> None:
        """NaN/Inf weights raise PrecisionError."""
        bad_key = sorted(valid_weights.keys())[0]
        bad_weights = {**valid_weights, bad_key: bad_val}
        config = _make_config_bypass_pydantic(bad_weights)
        with pytest.raises((ConfigurationError, PrecisionError)):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())

    @settings(max_examples=30)
    @given(
        bad_key=st.one_of(
            st.just(""),
            st.just("A_bad"),
            st.just("has-dash"),
            st.just("a" * 65),
        ),
    )
    def test_invalid_key_pattern_rejected(self, bad_key: str) -> None:
        """Keys not matching ^[a-z][a-z0-9_]*$ or >64 chars raise ConfigurationError."""
        bad_weights = {bad_key: 0.5}
        config = _make_config_bypass_pydantic(bad_weights)
        with pytest.raises(ConfigurationError):
            CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Decimal Type Invariant
# Validates: Requirements 3.5, NFR-2
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty4DecimalTypeInvariant:
    """Every monetary field in CapitalSummary is a Decimal instance."""

    @settings(max_examples=100)
    @given(
        weights=_valid_weights_dict(),
        equity=_positive_decimal(1000, 1_000_000),
        data=st.data(),
    )
    def test_all_summary_fields_are_decimal(
        self,
        weights: dict[str, float],
        equity: Decimal,
        data: st.DataObject,
    ) -> None:
        """For any valid config with optional positions, all monetary fields are Decimal."""
        config = _make_config(weights)
        ledger = VirtualLedger()

        for name in weights:
            n_pos = data.draw(st.integers(min_value=0, max_value=2), label=f"{name}_n")
            for _ in range(n_pos):
                pos = data.draw(_position_for_strategy(name), label=f"{name}_p")
                ledger.restore_position(pos)

        allocator = CapitalAllocator(config=config, ledger=ledger, kill_switch_event=asyncio.Event())
        allocator.update_account_equity(equity)

        for name in weights:
            summary = allocator.get_capital_summary(name)
            assert isinstance(summary.weight, Decimal), f"weight is {type(summary.weight)}"
            assert isinstance(summary.allocated, Decimal), f"allocated is {type(summary.allocated)}"
            assert isinstance(summary.exposure, Decimal), f"exposure is {type(summary.exposure)}"
            assert isinstance(summary.available, Decimal), f"available is {type(summary.available)}"


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Kill Switch Overrides All Capital Checks
# Validates: Requirements 8.1, 8.3
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty5KillSwitchOverride:
    """When kill switch is set, check() always returns False."""

    @settings(max_examples=100)
    @given(
        weights=_valid_weights_dict(),
        name=_valid_name(),
        notional=st.one_of(
            _positive_decimal(1, 100000),
            st.just(_ZERO),
            st.integers(min_value=-10000, max_value=-1).map(Decimal),
        ),
    )
    def test_kill_switch_always_false(
        self,
        weights: dict[str, float],
        name: str,
        notional: Decimal,
    ) -> None:
        """For any strategy name and notional, kill switch set → False."""
        config = _make_config(weights)
        kill_switch = asyncio.Event()
        kill_switch.set()
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=kill_switch)
        allocator.update_account_equity(Decimal("100000"))
        assert allocator.check(name, notional) is False


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Activation Gate Ordered Validation
# Validates: Requirements 6.1, 6.2, 6.3, 9.4
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty6ActivationGateOrdered:
    """validate_activation() checks are ordered: weight → equity → over-allocation."""

    @settings(max_examples=100)
    @given(
        weights=_valid_weights_dict(),
        equity=_positive_decimal(10000, 1_000_000),
    )
    def test_valid_activation_succeeds(self, weights: dict[str, float], equity: Decimal) -> None:
        """Valid config with equity and zero exposure → activation succeeds for all strategies."""
        config = _make_config(weights)
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        allocator.update_account_equity(equity)
        for name in weights:
            allocator.validate_activation(name)  # no exception

    @settings(max_examples=50)
    @given(weights=_valid_weights_dict())
    def test_missing_weight_detected_first(self, weights: dict[str, float]) -> None:
        """Unknown strategy name → error about 'no capital weight' (check a)."""
        config = _make_config(weights)
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        # equity is None — both check (a) and (b) would fail, but (a) fires first
        with pytest.raises(ConfigurationError, match="no capital weight"):
            allocator.validate_activation("nonexistent_strategy")

    @settings(max_examples=50)
    @given(weights=_valid_weights_dict())
    def test_none_equity_detected_second(self, weights: dict[str, float]) -> None:
        """Known strategy but equity None → error about 'equity not yet available' (check b)."""
        config = _make_config(weights)
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        name = sorted(weights.keys())[0]
        with pytest.raises(ConfigurationError, match="equity not yet available"):
            allocator.validate_activation(name)


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Invalid Equity Update Preserves Previous Value
# Validates: Requirements 5.2
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty7InvalidEquityPreserves:
    """Invalid equity updates do not change stored equity."""

    @settings(max_examples=100)
    @given(
        weights=_valid_weights_dict(),
        valid_equity=_positive_decimal(1000, 1_000_000),
        invalid_equity=st.sampled_from(
            [
                Decimal("0"),
                Decimal("-1"),
                Decimal("-999999"),
                Decimal("NaN"),
                Decimal("sNaN"),
                Decimal("Infinity"),
                Decimal("-Infinity"),
            ]
        ),
    )
    def test_invalid_update_preserves_previous(
        self,
        weights: dict[str, float],
        valid_equity: Decimal,
        invalid_equity: Decimal,
    ) -> None:
        """After a valid equity set, invalid update leaves equity unchanged."""
        config = _make_config(weights)
        allocator = CapitalAllocator(config=config, ledger=VirtualLedger(), kill_switch_event=asyncio.Event())
        allocator.update_account_equity(valid_equity)

        # Attempt invalid update
        allocator.update_account_equity(invalid_equity)

        # Verify equity unchanged via summary
        name = sorted(weights.keys())[0]
        summary = allocator.get_capital_summary(name)
        expected_allocated = valid_equity * summary.weight
        assert summary.allocated == expected_allocated
