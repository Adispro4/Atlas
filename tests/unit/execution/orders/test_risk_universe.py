"""Unit tests for RiskGate universe strategy gate-skipping logic.

Validates Req 11.1, 11.2, 11.3: when ``strategy_type="universe"``
Gates 3 (no-fly zone), 4 (signal freshness), and 9 (bracket check,
when ``bracket_policy=EXEMPT``) are skipped with DEBUG log.

All evaluate() calls use keyword-only syntax with ALL required params.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo


if TYPE_CHECKING:
    import pytest

from src.core.config import SystemConfig
from src.execution.orders.execution import VirtualLedger
from src.execution.orders.risk import BracketPolicy, RiskGate


# ── Copied helpers (from test_risk_gate.py — do NOT import) ──────────────────

_ZERO = Decimal("0")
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
    price_provider: Any = None,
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
        price_provider=price_provider,
    )


def _base_kwargs(  # noqa: PLR0913
    *,
    now_utc: datetime | None = None,
    timeframe: str = "5 mins",
    quantity: Decimal = Decimal("10"),
    last_price: Decimal = Decimal("150"),
    limit_price: Decimal | None = None,
    bracket_policy: BracketPolicy = BracketPolicy.MANDATORY,
    stop_loss_price: Decimal | None = Decimal("145"),
    take_profit_price: Decimal | None = Decimal("160"),
    is_exit_order: bool = False,
    allow_outside_rth: bool = False,
    virtual_ledger: VirtualLedger | None = None,
    strategy_type: str = "single_symbol",
) -> dict[str, Any]:
    """Build kwargs dict for evaluate() with defaults that pass all gates."""
    if now_utc is None:
        now_utc = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)  # 14:00 ET — within RTH, outside no-fly
    bar_close_time = now_utc - timedelta(seconds=5)  # fresh for 5-min
    return {
        "strategy_name": "test_strat",
        "symbol": "AAPL",
        "action": "BUY",
        "quantity": quantity,
        "limit_price": limit_price,
        "last_price": last_price,
        "bar_close_time": bar_close_time,
        "timeframe": timeframe,
        "bracket_policy": bracket_policy,
        "stop_loss_price": stop_loss_price,
        "take_profit_price": take_profit_price,
        "is_exit_order": is_exit_order,
        "allow_outside_rth": allow_outside_rth,
        "virtual_ledger": virtual_ledger,
        "now_utc": now_utc,
        "strategy_type": strategy_type,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Gate 3: No-fly zone skip for universe strategies
# ══════════════════════════════════════════════════════════════════════════════


class TestUniverseGate3Skip:
    """Gate 3: universe strategies skip the no-fly zone check."""

    def test_single_symbol_rejected_in_no_fly(self) -> None:
        """Baseline: single_symbol rejects at 15:56 ET (5 mins timeframe)."""
        now_et = datetime(2024, 6, 15, 15, 56, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(now_utc=now_utc, timeframe="5 mins", strategy_type="single_symbol"),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 3
        assert result.rejection_reason == "no_fly_zone"

    def test_universe_accepted_in_no_fly(self) -> None:
        """Universe strategy passes Gate 3 even during no-fly window."""
        now_et = datetime(2024, 6, 15, 15, 56, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(now_utc=now_utc, timeframe="5 mins", strategy_type="universe"),
        )
        assert result.outcome == "accepted"
        assert result.gate_number == 10

    def test_universe_skip_debug_log(self, caplog: pytest.LogCaptureFixture) -> None:
        """DEBUG log emitted when Gate 3 is skipped for universe."""
        now_et = datetime(2024, 6, 15, 15, 56, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        with caplog.at_level(logging.DEBUG, logger="src.execution.orders.risk"):
            gate.evaluate(
                **_base_kwargs(now_utc=now_utc, timeframe="5 mins", strategy_type="universe"),
            )
        assert any("Gate 3 SKIP" in m for m in caplog.messages)


# ══════════════════════════════════════════════════════════════════════════════
# Gate 4: Signal freshness skip for universe strategies
# ══════════════════════════════════════════════════════════════════════════════


class TestUniverseGate4Skip:
    """Gate 4: universe strategies skip signal freshness check."""

    def test_single_symbol_stale_rejected(self) -> None:
        """Baseline: single_symbol rejects stale signal (60s > 30s window)."""
        now_utc = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                now_utc=now_utc,
                timeframe="5 mins",
                strategy_type="single_symbol",
            ),
        )
        # Default _base_kwargs has bar_close_time = now - 5s, so it's fresh.
        # Set a stale bar_close_time explicitly.
        stale_bar = now_utc - timedelta(seconds=60)
        kwargs = _base_kwargs(now_utc=now_utc, timeframe="5 mins", strategy_type="single_symbol")
        kwargs["bar_close_time"] = stale_bar
        result = gate.evaluate(**kwargs)
        assert result.outcome == "rejected"
        assert result.gate_number == 4
        assert result.rejection_reason == "signal_stale"

    def test_universe_stale_accepted(self) -> None:
        """Universe strategy passes Gate 4 even with stale signal."""
        now_utc = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        stale_bar = now_utc - timedelta(seconds=60)
        gate = _make_gate()
        kwargs = _base_kwargs(now_utc=now_utc, timeframe="5 mins", strategy_type="universe")
        kwargs["bar_close_time"] = stale_bar
        result = gate.evaluate(**kwargs)
        assert result.outcome == "accepted"
        assert result.gate_number == 10

    def test_universe_skip_debug_log(self, caplog: pytest.LogCaptureFixture) -> None:
        """DEBUG log emitted when Gate 4 is skipped for universe."""
        now_utc = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        stale_bar = now_utc - timedelta(seconds=60)
        gate = _make_gate()
        kwargs = _base_kwargs(now_utc=now_utc, timeframe="5 mins", strategy_type="universe")
        kwargs["bar_close_time"] = stale_bar
        with caplog.at_level(logging.DEBUG, logger="src.execution.orders.risk"):
            gate.evaluate(**kwargs)
        assert any("Gate 4 SKIP" in m for m in caplog.messages)


# ══════════════════════════════════════════════════════════════════════════════
# Gate 9: Bracket check skip for universe strategies
# ══════════════════════════════════════════════════════════════════════════════


class TestUniverseGate9Skip:
    """Gate 9: universe+EXEMPT skips bracket check; MANDATORY still enforced."""

    def test_universe_exempt_no_brackets_accepted(self) -> None:
        """Universe + EXEMPT + no SL/TP → accepted (Gate 9 skipped)."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.EXEMPT,
                stop_loss_price=None,
                take_profit_price=None,
                strategy_type="universe",
            ),
        )
        assert result.outcome == "accepted"
        assert result.gate_number == 10

    def test_universe_mandatory_no_brackets_rejected(self) -> None:
        """Universe + MANDATORY + no SL/TP → rejected at Gate 9."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=None,
                take_profit_price=None,
                strategy_type="universe",
            ),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 9
        assert result.rejection_reason == "missing_brackets"

    def test_single_symbol_exempt_passes(self) -> None:
        """Single symbol + EXEMPT + no SL/TP → accepted (EXEMPT always skips)."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.EXEMPT,
                stop_loss_price=None,
                take_profit_price=None,
                strategy_type="single_symbol",
            ),
        )
        assert result.outcome == "accepted"
        assert result.gate_number == 10

    def test_single_symbol_mandatory_no_brackets_rejected(self) -> None:
        """Single symbol + MANDATORY + missing SL → rejected at Gate 9."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=None,
                take_profit_price=Decimal("160"),
                strategy_type="single_symbol",
            ),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 9
        assert result.rejection_reason == "missing_brackets"

    def test_universe_exempt_skip_debug_log(self, caplog: pytest.LogCaptureFixture) -> None:
        """DEBUG log emitted when Gate 9 is skipped for universe+EXEMPT."""
        gate = _make_gate()
        with caplog.at_level(logging.DEBUG, logger="src.execution.orders.risk"):
            gate.evaluate(
                **_base_kwargs(
                    bracket_policy=BracketPolicy.EXEMPT,
                    stop_loss_price=None,
                    take_profit_price=None,
                    strategy_type="universe",
                ),
            )
        assert any("Gate 9 SKIP" in m for m in caplog.messages)


# ══════════════════════════════════════════════════════════════════════════════
# Unchanged gates for universe strategies
# ══════════════════════════════════════════════════════════════════════════════


class TestUniverseUnchangedGates:
    """Gates 1, 2, 5, 6, 7, 8, 10 still evaluate normally for universe."""

    def test_gate1_kill_switch_still_rejects(self) -> None:
        """Kill switch → Gate 1 rejects even for universe strategies."""
        gate = _make_gate(kill_switch_set=True)
        result = gate.evaluate(
            **_base_kwargs(strategy_type="universe"),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 1
        assert result.rejection_reason == "kill_switch_active"

    def test_gate2_rth_still_checked(self) -> None:
        """RTH checker returns False → Gate 2 rejects for universe."""

        class _MockRTHChecker:
            def is_within_rth(self, symbol: str, now_utc: datetime) -> bool:
                return False

        gate = _make_gate(rth_checker=_MockRTHChecker())
        result = gate.evaluate(
            **_base_kwargs(strategy_type="universe", allow_outside_rth=False),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 2
        assert result.rejection_reason == "outside_rth"

    def test_gate5_size_cap_truncates(self) -> None:
        """Oversized quantity → Gate 5 truncates for universe."""
        gate = _make_gate(per_strategy_max_notional_usd=1000)
        result = gate.evaluate(
            **_base_kwargs(
                quantity=Decimal("1000"),
                last_price=Decimal("150"),
                strategy_type="universe",
            ),
        )
        # 1000 * 150 = 150k, cap = 1000 → truncated to ~6.666
        assert result.outcome == "truncated"
        assert result.gate_number == 5
        assert result.final_quantity is not None
        assert result.final_quantity < Decimal("1000")

    def test_gate6_concentration_still_checked(self) -> None:
        """Concentration limit still applies for universe strategies."""

        class _MockPriceProvider:
            def get_last_price(self, symbol: str) -> Decimal | None:
                return Decimal("150")

        gate = _make_gate(concentration_limit_pct=1.0, price_provider=_MockPriceProvider())  # 1% → very restrictive
        ledger = VirtualLedger()
        # Seed a large existing position to ensure concentration triggers.
        ledger.on_fill(
            strategy_name="other_strat",
            symbol="MSFT",
            fill_qty=Decimal("500"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=datetime(2024, 6, 15, 17, 0, 0, tzinfo=UTC),
            sec_type="STK",
        )
        result = gate.evaluate(
            **_base_kwargs(
                strategy_type="universe",
                quantity=Decimal("100"),
                virtual_ledger=ledger,
            ),
        )
        # With tiny concentration limit and large existing position, this should reject
        assert result.outcome == "rejected"
        assert result.gate_number == 6
        assert result.rejection_reason == "concentration_limit"

    def test_gate7_capital_still_checked(self) -> None:
        """Capital reservation still applies for universe strategies."""

        class _MockCapitalChecker:
            def check(self, strategy_name: str, notional: Decimal) -> bool:
                return False  # Always reject

        gate = _make_gate(capital_checker=_MockCapitalChecker())
        result = gate.evaluate(
            **_base_kwargs(strategy_type="universe"),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 7
        assert result.rejection_reason == "insufficient_capital"

    def test_gate8_price_cap_still_checked(self) -> None:
        """Entry limit price cap still applies for universe strategies."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                limit_price=Decimal("200"),  # 33% deviation from last=150
                last_price=Decimal("150"),
                strategy_type="universe",
            ),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 8
        assert result.rejection_reason == "price_cap_exceeded"

    def test_gate10_passes_for_universe(self) -> None:
        """Universe strategy with all gates clear reaches Gate 10."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(strategy_type="universe"),
        )
        assert result.outcome == "accepted"
        assert result.gate_number == 10


# ══════════════════════════════════════════════════════════════════════════════
# Default single_symbol unchanged behavior
# ══════════════════════════════════════════════════════════════════════════════


class TestSingleSymbolUnchanged:
    """Regression: strategy_type='single_symbol' (default) behaves identically."""

    def test_no_fly_rejection(self) -> None:
        """Single-symbol at 15:56 ET → rejected at Gate 3."""
        now_et = datetime(2024, 6, 15, 15, 56, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(now_utc=now_utc, timeframe="5 mins"),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 3
        assert result.rejection_reason == "no_fly_zone"

    def test_stale_signal_rejection(self) -> None:
        """Single-symbol with stale signal → rejected at Gate 4."""
        now_utc = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        stale_bar = now_utc - timedelta(seconds=60)
        gate = _make_gate()
        kwargs = _base_kwargs(now_utc=now_utc, timeframe="5 mins")
        kwargs["bar_close_time"] = stale_bar
        result = gate.evaluate(**kwargs)
        assert result.outcome == "rejected"
        assert result.gate_number == 4
        assert result.rejection_reason == "signal_stale"

    def test_missing_bracket_rejection(self) -> None:
        """Single-symbol + MANDATORY + missing SL → rejected at Gate 9."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=None,
                take_profit_price=Decimal("160"),
            ),
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 9
        assert result.rejection_reason == "missing_brackets"

    def test_default_strategy_type_is_single_symbol(self) -> None:
        """Calling without strategy_type uses 'single_symbol' default."""
        gate = _make_gate()
        # Build kwargs WITHOUT strategy_type (use evaluate default)
        kwargs = {
            "strategy_name": "test_strat",
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": Decimal("10"),
            "limit_price": None,
            "last_price": Decimal("150"),
            "bar_close_time": datetime(2024, 6, 15, 17, 59, 55, tzinfo=UTC),
            "timeframe": "5 mins",
            "bracket_policy": BracketPolicy.MANDATORY,
            "stop_loss_price": Decimal("145"),
            "take_profit_price": Decimal("160"),
            "is_exit_order": False,
            "allow_outside_rth": False,
            "virtual_ledger": None,
            "now_utc": datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC),
        }
        result = gate.evaluate(**kwargs)
        assert result.outcome == "accepted"
        assert result.gate_number == 10
