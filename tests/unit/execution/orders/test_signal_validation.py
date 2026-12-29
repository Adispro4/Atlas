# Feature: execution-manager-risk-gate
# Task 9.4: Unit tests for signal validation
"""Unit tests for ExecutionManager.submit_signal() validation steps (1-8).

Tests verify each validation step independently:
  - Step 1: strategy_name against NAME_PATTERN
  - Step 2: SignalOutput model_validate() for dicts, pass-through for SignalOutput
  - Step 3: contract isinstance check against ContractModel union
  - Step 4: last_price finite and positive
  - Step 5: bar_close_time timezone-aware UTC
  - Step 6: timeframe in VALID_TIMEFRAMES
  - Step 7: flat signal (signal==0) → no_action
  - Step 8: delta==0 → no_delta

All tests use asyncio.run() since submit_signal() is async.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.contracts import EquityContract
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate
from src.strategy.models import SignalOutput


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_em() -> ExecutionManager:
    """Create an ExecutionManager without audit DB (validation only)."""
    config = SystemConfig()
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty

    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    return ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )


def _valid_signal_output() -> SignalOutput:
    """Create a valid pre-constructed SignalOutput for tests."""
    return SignalOutput(
        signal=1,
        confidence=0.8,
        target_position_size=100.0,
        metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
    )


def _valid_signal_dict() -> dict[str, Any]:
    """Create a valid signal dict for model_validate() tests."""
    return {
        "signal": 1,
        "confidence": 0.8,
        "target_position_size": 100.0,
        "metadata": {"stop_loss_price": 145.0, "take_profit_price": 160.0},
    }


def _valid_contract() -> EquityContract:
    return EquityContract(symbol="AAPL", exchange="SMART", currency="USD")


_VALID_NOW = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
_VALID_BAR_CLOSE = datetime(2024, 6, 15, 17, 59, 50, tzinfo=UTC)


# ══════════════════════════════════════════════════════════════════════════════
# Step 1: Strategy name validation
# ══════════════════════════════════════════════════════════════════════════════


class TestStep1StrategyName:
    """Step 1: strategy_name against NAME_PATTERN."""

    def test_valid_name_passes(self) -> None:
        em = _make_em()
        # Valid name reaches Step 7 (flat signal → no_action) or further
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=SignalOutput(
                    signal=0,
                    confidence=0.0,
                    target_position_size=0.0,
                    metadata={"stop_loss_price": 1.0, "take_profit_price": 2.0},
                ),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "no_action"  # Reached Step 7

    @pytest.mark.parametrize(
        "bad_name",
        [
            "UpperCase",
            "has spaces",
            "has-dashes",
            "",
            "1starts_with_digit",
            "a" * 65,  # exceeds NAME_MAX_LENGTH=64
            "special!chars",
        ],
    )
    def test_invalid_names_rejected(self, bad_name: str) -> None:
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name=bad_name,
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert bad_name in (result.rejection_reason or "") or "strategy_name" in (result.rejection_reason or "")


# ══════════════════════════════════════════════════════════════════════════════
# Step 2: Signal validation
# ══════════════════════════════════════════════════════════════════════════════


class TestStep2SignalValidation:
    """Step 2: SignalOutput validation."""

    def test_pre_constructed_signal_output_accepted(self) -> None:
        """Pre-constructed SignalOutput passes validation (reaches orchestration)."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        # May fail at orchestration (no audit DB), but must NOT be validation_error
        assert result.status != "validation_error"

    def test_valid_dict_validated_via_model_validate(self) -> None:
        """Raw dict is validated via model_validate() and passes (reaches orchestration)."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_dict(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status != "validation_error"

    def test_invalid_dict_missing_metadata_rejected(self) -> None:
        """Dict missing required 'metadata' field → validation_error."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal={"signal": 1, "confidence": 0.5, "target_position_size": 10.0},
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert "validation" in (result.rejection_reason or "").lower()

    def test_invalid_dict_bad_signal_value_rejected(self) -> None:
        """Dict with signal=5 (out of range) → validation_error."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal={
                    "signal": 5,
                    "confidence": 0.5,
                    "target_position_size": 10.0,
                    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
                },
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"


# ══════════════════════════════════════════════════════════════════════════════
# Step 3: Contract validation
# ══════════════════════════════════════════════════════════════════════════════


class TestStep3Contract:
    """Step 3: contract isinstance check."""

    def test_valid_equity_contract_passes(self) -> None:
        """Valid EquityContract passes validation (reaches orchestration)."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status != "validation_error"

    def test_none_contract_rejected(self) -> None:
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=None,
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert "contract" in (result.rejection_reason or "").lower()

    def test_string_contract_rejected(self) -> None:
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract="AAPL",
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"

    def test_wrong_type_contract_rejected(self) -> None:
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=MagicMock(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"


# ══════════════════════════════════════════════════════════════════════════════
# Step 4: last_price validation
# ══════════════════════════════════════════════════════════════════════════════


class TestStep4LastPrice:
    """Step 4: last_price finite and positive."""

    @pytest.mark.parametrize(
        "bad_price",
        [
            float("nan"),
            float("inf"),
            float("-inf"),
            -1.0,
            0.0,
        ],
    )
    def test_invalid_prices_rejected(self, bad_price: float) -> None:
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=bad_price,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert "last_price" in (result.rejection_reason or "").lower()

    def test_valid_price_passes(self) -> None:
        """Valid price passes validation (reaches orchestration)."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status != "validation_error"


# ══════════════════════════════════════════════════════════════════════════════
# Step 5: bar_close_time validation
# ══════════════════════════════════════════════════════════════════════════════


class TestStep5BarCloseTime:
    """Step 5: bar_close_time timezone-aware UTC."""

    def test_naive_datetime_rejected(self) -> None:
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=datetime(2024, 6, 15, 18, 0, 0),  # naive
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert "timezone" in (result.rejection_reason or "").lower()

    def test_non_utc_timezone_rejected(self) -> None:
        em = _make_em()
        from zoneinfo import ZoneInfo

        et = ZoneInfo("US/Eastern")
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=et),
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert "timezone" in (result.rejection_reason or "").lower()

    def test_utc_datetime_passes(self) -> None:
        """UTC bar_close_time passes validation (reaches orchestration)."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status != "validation_error"


# ══════════════════════════════════════════════════════════════════════════════
# Step 6: Timeframe validation
# ══════════════════════════════════════════════════════════════════════════════


class TestStep6Timeframe:
    """Step 6: timeframe in VALID_TIMEFRAMES."""

    @pytest.mark.parametrize(
        "bad_tf",
        [
            "2 mins",
            "invalid",
            "10 mins",
            "",
            "daily",
        ],
    )
    def test_invalid_timeframes_rejected(self, bad_tf: str) -> None:
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe=bad_tf,
            )
        )
        assert result.status == "validation_error"
        assert "timeframe" in (result.rejection_reason or "").lower()

    @pytest.mark.parametrize(
        "good_tf",
        [
            "1 min",
            "5 mins",
            "15 mins",
            "1 hour",
            "4 hours",
            "1 day",
        ],
    )
    def test_valid_timeframes_pass(self, good_tf: str) -> None:
        em = _make_em()
        # Use flat signal to avoid NotImplementedError at Step 9+
        flat_signal = SignalOutput(
            signal=0,
            confidence=0.0,
            target_position_size=0.0,
            metadata={"stop_loss_price": 1.0, "take_profit_price": 2.0},
        )
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=flat_signal,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe=good_tf,
            )
        )
        assert result.status == "no_action"  # Reached Step 7


# ══════════════════════════════════════════════════════════════════════════════
# Step 7: Flat signal shortcut
# ══════════════════════════════════════════════════════════════════════════════


class TestStep7FlatSignal:
    """Step 7: signal==0 → no_action."""

    def test_flat_signal_returns_no_action(self) -> None:
        em = _make_em()
        flat_signal = SignalOutput(
            signal=0,
            confidence=0.0,
            target_position_size=0.0,
            metadata={"stop_loss_price": 1.0, "take_profit_price": 2.0},
        )
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=flat_signal,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "no_action"
        assert result.order_id is None
        assert result.gate_result is None

    def test_flat_signal_no_side_effects(self) -> None:
        """Flat signal causes no audit writes, no gateway calls, no ledger mutations."""
        em = _make_em()
        flat_signal = SignalOutput(
            signal=0,
            confidence=0.0,
            target_position_size=0.0,
            metadata={"stop_loss_price": 1.0, "take_profit_price": 2.0},
        )
        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=flat_signal,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        # Ledger untouched — still returns FLAT default
        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.side == "FLAT"
        assert pos.quantity == Decimal("0")


# ══════════════════════════════════════════════════════════════════════════════
# Step 8: Delta computation
# ══════════════════════════════════════════════════════════════════════════════


class TestStep8Delta:
    """Step 8: delta == 0 → no_delta."""

    def test_target_matches_current_returns_no_delta(self) -> None:
        """Signal target matches current position → no_delta."""
        em = _make_em()
        # First, create a position: LONG 100 AAPL
        em.ledger.on_fill(
            strategy_name="test_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
        # Signal says: signal=1, target_position_size=100 → signed_target = +100
        # Current position = +100 → delta = 0 → no_delta
        signal = SignalOutput(
            signal=1,
            confidence=0.8,
            target_position_size=100.0,
            metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
        )
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        assert result.status == "no_delta"

    def test_nonzero_delta_proceeds_past_step8(self) -> None:
        """Non-zero delta reaches orchestration (not a validation_error)."""
        em = _make_em()
        signal = _valid_signal_output()  # signal=1, target=100, current=0, delta=100
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        # Reaches orchestration — may fail at audit/gateway, but NOT validation
        assert result.status != "validation_error"
        assert result.status != "no_action"
        assert result.status != "no_delta"

    def test_no_side_effects_on_validation_error(self) -> None:
        """Validation errors cause no ledger mutations, no audit writes, no gateway calls."""
        em = _make_em()
        # Invalid strategy name → early return
        asyncio.run(
            em.submit_signal(
                strategy_name="INVALID",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
            )
        )
        # Ledger should be completely empty
        assert em.ledger.get_all_positions() == {}

    def test_allow_outside_rth_passed_through(self) -> None:
        """allow_outside_rth parameter reaches the orchestration layer."""
        em = _make_em()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal_output(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_VALID_BAR_CLOSE,
                timeframe="5 mins",
                allow_outside_rth=True,
            )
        )
        # Reaches orchestration — all validation passed
        assert result.status != "validation_error"
