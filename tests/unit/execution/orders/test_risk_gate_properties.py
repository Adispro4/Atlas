# Feature: execution-manager-risk-gate, Property 1: Gate Ordering Invariant
# Feature: execution-manager-risk-gate, Property 9: Signal Freshness Permanence
# Feature: execution-manager-risk-gate, Property 12: Truncation is Gate 5 Exclusive
"""Property-based tests for RiskGate correctness invariants.

Uses Hypothesis to generate random signal parameters and verify that
the RiskGate maintains its core correctness properties under
arbitrary input.

Properties tested:
  - Property 1: Gates evaluated in strict order 1-10; rejection at N means
    no gate > N was evaluated.
  - Property 9: Stale signals are always permanently rejected at Gate 4.
  - Property 12: Only Gate 5 ever produces outcome ``"truncated"``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.execution.orders.risk import BracketPolicy, RiskGate


# ── Shared helpers ────────────────────────────────────────────────────────────

_ZERO = Decimal("0")


def _make_config(**overrides: Any) -> SystemConfig:
    """Create a minimal SystemConfig with optional risk overrides."""
    risk = {
        "per_strategy_max_notional_usd": 250000,
        "per_strategy_max_contracts": 10000,
        "max_position_size_usd": 500000,
        "concentration_limit_pct": 99.0,
        **overrides,
    }
    return SystemConfig(risk=risk)


def _make_gate(
    *,
    config: SystemConfig | None = None,
    kill_switch_set: bool = False,
    rth_checker: Any = None,
    capital_checker: Any = None,
    rate_limiter: Any = None,
    **config_overrides: Any,
) -> RiskGate:
    """Create a RiskGate with permissive defaults for property testing."""
    if config is None:
        config = _make_config(**config_overrides)
    ks = asyncio.Event()
    if kill_switch_set:
        ks.set()
    return RiskGate(
        config=config,
        kill_switch_event=ks,
        rth_checker=rth_checker,
        capital_checker=capital_checker,
        rate_limiter=rate_limiter,
    )


# Safe base timestamp: 14:00 ET (18:00 UTC) — within RTH, outside no-fly zone.
_BASE_NOW = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)


# ── Instrumented protocol mocks ──────────────────────────────────────────────


class _InstrumentedRTHChecker:
    """RTH checker that records whether it was called and returns a configurable result."""

    def __init__(self, within_rth: bool) -> None:
        self._within_rth = within_rth
        self.called = False

    def is_within_rth(self, symbol: str, now_utc: datetime) -> bool:
        self.called = True
        return self._within_rth


class _InstrumentedCapitalChecker:
    """Capital checker that records whether it was called and returns a configurable result."""

    def __init__(self, has_capital: bool) -> None:
        self._has_capital = has_capital
        self.called = False

    def check(self, strategy_name: str, notional: Decimal) -> bool:
        self.called = True
        return self._has_capital


class _InstrumentedRateLimiter:
    """Rate limiter that records whether pending_count was accessed."""

    def __init__(self, pending: int) -> None:
        self._pending = pending
        self.accessed = False

    @property
    def pending_count(self) -> int:
        self.accessed = True
        return self._pending


# ── Hypothesis strategies ────────────────────────────────────────────────────

_timeframe_strategy = st.sampled_from(["1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"])
_price_strategy = st.integers(min_value=1, max_value=1000).map(lambda x: Decimal(x))
_qty_strategy = st.integers(min_value=1, max_value=100).map(lambda x: Decimal(x))
_action_strategy = st.sampled_from(["BUY", "SELL"])
_bracket_policy_strategy = st.sampled_from([BracketPolicy.MANDATORY, BracketPolicy.EXEMPT])


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Gate Ordering Invariant
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty1GateOrderingInvariant:
    """Property 1: Gate Ordering Invariant.

    For any signal submitted to the risk gate, gates SHALL be evaluated
    in strict order 1 through 10. If gate N rejects, no gate with
    number > N SHALL have been evaluated.

    Validates: Requirements 2.1
    """

    @given(
        timeframe=_timeframe_strategy,
        qty=_qty_strategy,
        price=_price_strategy,
        action=_action_strategy,
        bracket_policy=_bracket_policy_strategy,
    )
    @settings(max_examples=200)
    def test_gate1_rejection_blocks_all_subsequent_gates(
        self,
        timeframe: str,
        qty: Decimal,
        price: Decimal,
        action: str,
        bracket_policy: BracketPolicy,
    ) -> None:
        """When kill switch is set (Gate 1 rejects), no later gate runs."""
        rth = _InstrumentedRTHChecker(within_rth=False)
        cap = _InstrumentedCapitalChecker(has_capital=False)
        limiter = _InstrumentedRateLimiter(pending=999)

        gate = _make_gate(
            kill_switch_set=True,
            rth_checker=rth,
            capital_checker=cap,
            rate_limiter=limiter,
        )

        bar_close = _BASE_NOW - timedelta(seconds=1)
        result = gate.evaluate(
            strategy_name="prop1_strat",
            symbol="TEST",
            action=action,
            quantity=qty,
            limit_price=price,
            last_price=price,
            bar_close_time=bar_close,
            timeframe=timeframe,
            bracket_policy=bracket_policy,
            stop_loss_price=price - Decimal("1"),
            take_profit_price=price + Decimal("1"),
            is_exit_order=False,
            now_utc=_BASE_NOW,
        )

        assert result.outcome == "rejected"
        assert result.gate_number == 1
        # No subsequent gate should have been evaluated
        assert not rth.called, "Gate 2 (RTH) was called after Gate 1 rejection"
        assert not cap.called, "Gate 7 (capital) was called after Gate 1 rejection"
        assert not limiter.accessed, "Gate 10 (rate limiter) was accessed after Gate 1 rejection"

    @given(
        timeframe=_timeframe_strategy,
        qty=_qty_strategy,
        price=_price_strategy,
        action=_action_strategy,
    )
    @settings(max_examples=200)
    def test_gate2_rejection_blocks_subsequent_gates(
        self,
        timeframe: str,
        qty: Decimal,
        price: Decimal,
        action: str,
    ) -> None:
        """When RTH checker rejects (Gate 2), gates 7+ are not evaluated."""
        rth = _InstrumentedRTHChecker(within_rth=False)
        cap = _InstrumentedCapitalChecker(has_capital=False)
        limiter = _InstrumentedRateLimiter(pending=999)

        gate = _make_gate(
            kill_switch_set=False,
            rth_checker=rth,
            capital_checker=cap,
            rate_limiter=limiter,
        )

        bar_close = _BASE_NOW - timedelta(seconds=1)
        result = gate.evaluate(
            strategy_name="prop1_strat",
            symbol="TEST",
            action=action,
            quantity=qty,
            limit_price=price,
            last_price=price,
            bar_close_time=bar_close,
            timeframe=timeframe,
            bracket_policy=BracketPolicy.EXEMPT,
            stop_loss_price=None,
            take_profit_price=None,
            is_exit_order=False,
            allow_outside_rth=False,
            now_utc=_BASE_NOW,
        )

        assert result.outcome == "rejected"
        assert result.gate_number == 2
        assert rth.called, "Gate 2 must be evaluated"
        assert not cap.called, "Gate 7 should not be evaluated after Gate 2 rejection"
        assert not limiter.accessed, "Gate 10 should not be accessed after Gate 2 rejection"

    @given(
        qty=_qty_strategy,
        price=_price_strategy,
        action=_action_strategy,
    )
    @settings(max_examples=100)
    def test_accepted_signal_reaches_gate_10(
        self,
        qty: Decimal,
        price: Decimal,
        action: str,
    ) -> None:
        """A fully accepted signal reaches Gate 10 (advisory)."""
        rth = _InstrumentedRTHChecker(within_rth=True)
        cap = _InstrumentedCapitalChecker(has_capital=True)
        limiter = _InstrumentedRateLimiter(pending=0)

        gate = _make_gate(
            kill_switch_set=False,
            rth_checker=rth,
            capital_checker=cap,
            rate_limiter=limiter,
        )

        bar_close = _BASE_NOW - timedelta(seconds=1)
        result = gate.evaluate(
            strategy_name="prop1_strat",
            symbol="TEST",
            action=action,
            quantity=qty,
            limit_price=None,
            last_price=price,
            bar_close_time=bar_close,
            timeframe="5 mins",
            bracket_policy=BracketPolicy.EXEMPT,
            stop_loss_price=None,
            take_profit_price=None,
            is_exit_order=False,
            allow_outside_rth=True,
            now_utc=_BASE_NOW,
        )

        assert result.outcome in ("accepted", "truncated")
        # RTH checker not called because allow_outside_rth=True — that's correct
        assert cap.called, "Gate 7 (capital) must be evaluated for accepted signals"
        assert limiter.accessed, "Gate 10 (rate limiter) must be accessed for accepted signals"


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: Signal Freshness Permanence
# ══════════════════════════════════════════════════════════════════════════════


# Freshness windows for non-daily timeframes (seconds)
_FRESHNESS_SECONDS: dict[str, int] = {
    "1 min": 15,
    "5 mins": 30,
    "15 mins": 90,
    "1 hour": 300,
    "4 hours": 600,
}


class TestProperty9SignalFreshnessPermanence:
    """Property 9: Signal Freshness Permanence.

    For any signal that exceeds its timeframe-proportional freshness
    window, the signal SHALL be permanently discarded. No mechanism
    SHALL queue, retry, or re-evaluate a stale signal.

    Validates: Requirements 6.1, 6.2
    """

    @given(
        timeframe=st.sampled_from(list(_FRESHNESS_SECONDS.keys())),
        extra_seconds=st.integers(min_value=1, max_value=3600),
        price=_price_strategy,
        qty=_qty_strategy,
    )
    @settings(max_examples=200)
    def test_stale_signal_always_rejected_at_gate4(
        self,
        timeframe: str,
        extra_seconds: int,
        price: Decimal,
        qty: Decimal,
    ) -> None:
        """Any signal past its freshness window is rejected at Gate 4."""
        window_seconds = _FRESHNESS_SECONDS[timeframe]
        bar_close = _BASE_NOW - timedelta(seconds=window_seconds + extra_seconds)

        gate = _make_gate(kill_switch_set=False)
        result = gate.evaluate(
            strategy_name="prop9_strat",
            symbol="TEST",
            action="BUY",
            quantity=qty,
            limit_price=None,
            last_price=price,
            bar_close_time=bar_close,
            timeframe=timeframe,
            bracket_policy=BracketPolicy.EXEMPT,
            stop_loss_price=None,
            take_profit_price=None,
            is_exit_order=False,
            allow_outside_rth=True,
            now_utc=_BASE_NOW,
        )

        assert result.outcome == "rejected"
        assert result.gate_number == 4
        assert result.rejection_reason == "signal_stale"

    @given(price=_price_strategy, qty=_qty_strategy)
    @settings(max_examples=50)
    def test_daily_timeframe_never_stale(self, price: Decimal, qty: Decimal) -> None:
        """Daily timeframe signals are never rejected for staleness."""
        # bar_close_time 48 hours ago — still fresh for daily
        bar_close = _BASE_NOW - timedelta(hours=48)

        gate = _make_gate(kill_switch_set=False)
        result = gate.evaluate(
            strategy_name="prop9_daily",
            symbol="TEST",
            action="BUY",
            quantity=qty,
            limit_price=None,
            last_price=price,
            bar_close_time=bar_close,
            timeframe="1 day",
            bracket_policy=BracketPolicy.EXEMPT,
            stop_loss_price=None,
            take_profit_price=None,
            is_exit_order=False,
            allow_outside_rth=True,
            now_utc=_BASE_NOW,
        )

        # Should not be rejected for staleness (may be rejected by other gates)
        if result.outcome == "rejected":
            assert result.rejection_reason != "signal_stale"


# ══════════════════════════════════════════════════════════════════════════════
# Property 12: Truncation is Gate 5 Exclusive
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty12TruncationIsGate5Exclusive:
    """Property 12: Truncation is Gate 5 Exclusive.

    For any signal passing through the 10-gate risk pipeline, only
    Gate 5 (Static Size Cap) SHALL modify the order quantity. All
    other gates SHALL either accept (pass-through) or reject
    (stop pipeline) - never truncate.

    Validates: Requirements 2.6
    """

    @given(
        qty=st.integers(min_value=1, max_value=10000).map(lambda x: Decimal(x)),
        price=st.integers(min_value=10, max_value=500).map(lambda x: Decimal(x)),
        action=_action_strategy,
        bracket_policy=_bracket_policy_strategy,
    )
    @settings(max_examples=300)
    def test_truncation_outcome_always_gate_5(
        self,
        qty: Decimal,
        price: Decimal,
        action: str,
        bracket_policy: BracketPolicy,
    ) -> None:
        """If outcome is 'truncated', gate_number must be 5."""
        # Use moderate caps so some inputs trigger truncation
        gate = _make_gate(
            per_strategy_max_notional_usd=5000,
            per_strategy_max_contracts=50,
            max_position_size_usd=10000,
            concentration_limit_pct=99.0,
        )

        bar_close = _BASE_NOW - timedelta(seconds=1)

        # Provide brackets for MANDATORY policy
        sl = price - Decimal("1") if price > Decimal("1") else Decimal("0.5")
        tp = price + Decimal("1")

        result = gate.evaluate(
            strategy_name="prop12_strat",
            symbol="TEST",
            action=action,
            quantity=qty,
            limit_price=None,
            last_price=price,
            bar_close_time=bar_close,
            timeframe="5 mins",
            bracket_policy=bracket_policy,
            stop_loss_price=sl if bracket_policy == BracketPolicy.MANDATORY else None,
            take_profit_price=tp if bracket_policy == BracketPolicy.MANDATORY else None,
            is_exit_order=False,
            allow_outside_rth=True,
            now_utc=_BASE_NOW,
        )

        if result.outcome == "truncated":
            assert result.gate_number == 5, f"Truncation at gate {result.gate_number} — only Gate 5 may truncate"

    @given(
        qty=st.integers(min_value=1, max_value=10000).map(lambda x: Decimal(x)),
        price=st.integers(min_value=10, max_value=500).map(lambda x: Decimal(x)),
    )
    @settings(max_examples=200)
    def test_non_gate5_never_produces_truncated(
        self,
        qty: Decimal,
        price: Decimal,
    ) -> None:
        """No gate other than 5 ever produces a 'truncated' outcome."""
        gate = _make_gate(
            per_strategy_max_notional_usd=5000,
            per_strategy_max_contracts=50,
            max_position_size_usd=10000,
            concentration_limit_pct=99.0,
        )

        bar_close = _BASE_NOW - timedelta(seconds=1)
        result = gate.evaluate(
            strategy_name="prop12_check",
            symbol="TEST",
            action="BUY",
            quantity=qty,
            limit_price=None,
            last_price=price,
            bar_close_time=bar_close,
            timeframe="5 mins",
            bracket_policy=BracketPolicy.EXEMPT,
            stop_loss_price=None,
            take_profit_price=None,
            is_exit_order=False,
            allow_outside_rth=True,
            now_utc=_BASE_NOW,
        )

        # The outcome is one of: accepted, rejected, truncated
        if result.outcome == "truncated":
            assert result.gate_number == 5
        elif result.outcome == "rejected":
            # rejected outcomes can come from any gate — that's fine
            assert 1 <= result.gate_number <= 10
        else:
            assert result.outcome == "accepted"
            assert result.gate_number == 10
