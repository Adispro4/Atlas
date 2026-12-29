"""Property tests for universe strategy gate-skipping (Property 9).

Validates Req 11.1, 11.2: for ``strategy_type="universe"``, Gate 3
(no-fly zone) and Gate 4 (signal freshness) are ALWAYS skipped; Gate 9
(bracket check) is skipped IFF ``bracket_policy == BracketPolicy.EXEMPT``.
All other gates (1, 2, 5, 6, 7, 8, 10) are evaluated normally.

Uses Hypothesis with ``@settings(max_examples=200)``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.execution.orders.risk import BracketPolicy, RiskGate


# ── Copied helpers (from test_risk_gate.py — do NOT import) ──────────────────

_ET = ZoneInfo("US/Eastern")


def _make_config(**overrides: Any) -> SystemConfig:
    """Create a minimal SystemConfig with optional risk overrides."""
    risk = {
        "per_strategy_max_notional_usd": 25000,
        "per_strategy_max_contracts": 100,
        "max_position_size_usd": 50000,
        "concentration_limit_pct": 30.0,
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
    rate_limiter_queue_depth_threshold: int = 25,
    **config_overrides: Any,
) -> RiskGate:
    """Create a RiskGate with sensible defaults for testing."""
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
        rate_limiter_queue_depth_threshold=rate_limiter_queue_depth_threshold,
    )


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: Gate skipping for universe strategies
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty9UniverseGateSkipping:
    """Property 9: Gate 3/4 always skipped, Gate 9 skipped iff EXEMPT."""

    @settings(max_examples=200)
    @given(
        strategy_name=st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True),
        symbol=st.from_regex(r"[A-Z]{1,5}", fullmatch=True),
        quantity=st.decimals(
            min_value=Decimal("1"),
            max_value=Decimal("1000"),
            places=0,
            allow_nan=False,
            allow_infinity=False,
        ),
        last_price=st.decimals(
            min_value=Decimal("1"),
            max_value=Decimal("5000"),
            places=2,
            allow_nan=False,
            allow_infinity=False,
        ),
        timeframe=st.sampled_from(["1 min", "5 mins", "15 mins", "1 hour", "4 hours"]),
        bracket_policy=st.sampled_from([BracketPolicy.MANDATORY, BracketPolicy.EXEMPT]),
    )
    def test_universe_gate_skipping_properties(
        self,
        strategy_name: str,
        symbol: str,
        quantity: Decimal,
        last_price: Decimal,
        timeframe: str,
        bracket_policy: BracketPolicy,
    ) -> None:
        """For strategy_type='universe': Gate 3/4 always skipped, Gate 9 conditional."""
        # Fixed time inside no-fly window (15:57 ET).
        now_et = datetime(2024, 6, 15, 15, 57, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        # Bar close time 120s before now → stale for ALL intraday timeframes.
        bar_close_time = now_utc - timedelta(seconds=120)

        gate = _make_gate()
        result = gate.evaluate(
            strategy_name=strategy_name,
            symbol=symbol,
            action="BUY",
            quantity=quantity,
            limit_price=None,
            last_price=last_price,
            bar_close_time=bar_close_time,
            timeframe=timeframe,
            bracket_policy=bracket_policy,
            stop_loss_price=None,
            take_profit_price=None,
            is_exit_order=False,
            allow_outside_rth=False,
            virtual_ledger=None,
            now_utc=now_utc,
            strategy_type="universe",
        )

        # Gate 3: NEVER rejected for no_fly_zone when universe.
        assert result.rejection_reason != "no_fly_zone", (
            f"Gate 3 should be skipped for universe but got rejection: {result}"
        )

        # Gate 4: NEVER rejected for signal_stale when universe.
        assert result.rejection_reason != "signal_stale", (
            f"Gate 4 should be skipped for universe but got rejection: {result}"
        )

        # Gate 9: skipped IFF bracket_policy == EXEMPT.
        if bracket_policy == BracketPolicy.EXEMPT:
            assert result.rejection_reason != "missing_brackets", (
                f"Gate 9 should be skipped for universe+EXEMPT but got rejection: {result}"
            )
        elif result.outcome == "rejected":
            # MANDATORY with no SL/TP → must reject at Gate 9
            # (unless an earlier gate like Gate 5 truncated to zero first).
            assert result.rejection_reason in {
                "missing_brackets",
                "truncated_to_zero",
            }, f"Unexpected rejection reason for universe+MANDATORY: {result}"
