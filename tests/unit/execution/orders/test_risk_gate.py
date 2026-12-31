# Feature: execution-manager-risk-gate
# Task 7.2: Unit tests for each individual risk gate
"""Unit tests for RiskGate — one test class per gate.

Tests verify each gate individually by constructing inputs that
pass all preceding gates and trigger only the gate under test.

All tests use injectable ``now_utc`` to avoid wall-clock dependence.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from src.core.config import SystemConfig
from src.execution.orders.execution import AuditedOrder, VirtualLedger
from src.execution.orders.risk import BracketPolicy, RiskGate


# ── Shared helpers ────────────────────────────────────────────────────────────

_ZERO = Decimal("0")
_ET = ZoneInfo("US/Eastern")


def _make_config(**overrides: Any) -> SystemConfig:
    """Create a minimal SystemConfig with optional risk overrides."""
    risk = {
        "per_strategy_max_notional": 25000,
        "per_strategy_max_contracts": 100,
        "max_position_size": 50000,
        "concentration_limit_pct": 30.0,
        **overrides,
    }
    return SystemConfig(risk=risk)


def _make_gate(  # noqa: PLR0913
    *,
    config: SystemConfig | None = None,
    kill_switch_set: bool = False,
    rth_checker: Any = None,
    capital_checker: Any = None,
    rate_limiter: Any = None,
    rate_limiter_queue_depth_threshold: int = 25,
    price_provider: Any = None,
    equity: Decimal | None | str = "not wired",
    halted: bool = False,
    entry_block: Any = None,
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
        equity_provider=None if isinstance(equity, str) else lambda: equity,
        halt_checker=lambda: halted,
        entry_block=entry_block,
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
    **extra: Any,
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
        **extra,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Gate 1: Kill switch
# ══════════════════════════════════════════════════════════════════════════════


class TestGate1KillSwitch:
    """Gate 1: kill switch event blocks all orders."""

    def test_kill_switch_set_rejects(self) -> None:
        gate = _make_gate(kill_switch_set=True)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "rejected"
        assert result.gate_number == 1
        assert result.rejection_reason == "kill_switch_active"

    def test_kill_switch_clear_passes(self) -> None:
        gate = _make_gate(kill_switch_set=False)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "accepted"
        assert result.gate_number == 10


# ══════════════════════════════════════════════════════════════════════════════
# Gate 2: RTH check
# ══════════════════════════════════════════════════════════════════════════════


class _MockRTHChecker:
    """Mock RTH checker that returns a fixed result."""

    def __init__(self, within_rth: bool) -> None:
        self._within_rth = within_rth
        self.called = False

    def is_within_rth(self, symbol: str, now_utc: datetime) -> bool:
        self.called = True
        return self._within_rth


class TestGate2RTH:
    """Gate 2: Regular Trading Hours check."""

    def test_rth_checker_returns_false_rejects(self) -> None:
        checker = _MockRTHChecker(within_rth=False)
        gate = _make_gate(rth_checker=checker)
        result = gate.evaluate(**_base_kwargs(allow_outside_rth=False))
        assert result.outcome == "rejected"
        assert result.gate_number == 2
        assert result.rejection_reason == "outside_rth"

    def test_rth_checker_returns_true_passes(self) -> None:
        checker = _MockRTHChecker(within_rth=True)
        gate = _make_gate(rth_checker=checker)
        result = gate.evaluate(**_base_kwargs(allow_outside_rth=False))
        assert result.outcome == "accepted"

    def test_allow_outside_rth_skips_gate(self) -> None:
        """allow_outside_rth=True bypasses Gate 2 regardless of checker."""
        checker = _MockRTHChecker(within_rth=False)
        gate = _make_gate(rth_checker=checker)
        result = gate.evaluate(**_base_kwargs(allow_outside_rth=True))
        assert result.outcome == "accepted"
        assert not checker.called

    def test_no_checker_passes_by_default(self) -> None:
        """No RTH checker injected + allow_outside_rth=False → pass (stub)."""
        gate = _make_gate(rth_checker=None)
        result = gate.evaluate(**_base_kwargs(allow_outside_rth=False))
        assert result.outcome == "accepted"


# ══════════════════════════════════════════════════════════════════════════════
# Gate 3: No-fly zone
# ══════════════════════════════════════════════════════════════════════════════


class TestGate3NoFlyZone:
    """Gate 3: session-close no-fly zone (15:55-16:00 ET)."""

    def test_in_no_fly_zone_rejects(self) -> None:
        """15:56 ET with 5-min timeframe → reject."""
        # 15:56 ET = 19:56 UTC (EDT, UTC-4)
        now_et = datetime(2024, 6, 15, 15, 56, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(now_utc=now_utc, timeframe="5 mins"))
        assert result.outcome == "rejected"
        assert result.gate_number == 3
        assert result.rejection_reason == "no_fly_zone"

    def test_daily_timeframe_exempt(self) -> None:
        """Daily strategy exempt from session-close no-fly zone."""
        now_et = datetime(2024, 6, 15, 15, 56, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(now_utc=now_utc, timeframe="1 day"))
        assert result.outcome == "accepted"

    def test_exit_order_exempt(self) -> None:
        """Exit orders pass through no-fly zone."""
        now_et = datetime(2024, 6, 15, 15, 57, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(now_utc=now_utc, is_exit_order=True))
        assert result.outcome == "accepted"

    def test_outside_no_fly_zone_passes(self) -> None:
        """14:30 ET (well before 15:55) → pass."""
        now_et = datetime(2024, 6, 15, 14, 30, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(now_utc=now_utc))
        assert result.outcome == "accepted"

    @pytest.mark.parametrize("timeframe", ["1 min", "5 mins", "15 mins", "1 hour", "4 hours"])
    def test_all_intraday_timeframes_blocked(self, timeframe: str) -> None:
        """All intraday timeframes blocked during no-fly zone."""
        now_et = datetime(2024, 6, 15, 15, 58, 0, tzinfo=_ET)
        now_utc = now_et.astimezone(UTC)
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(now_utc=now_utc, timeframe=timeframe))
        assert result.outcome == "rejected"
        assert result.gate_number == 3


# ══════════════════════════════════════════════════════════════════════════════
# Gate 4: Signal freshness
# ══════════════════════════════════════════════════════════════════════════════


class TestGate4SignalFreshness:
    """Gate 4: timeframe-proportional signal freshness windows."""

    def test_fresh_signal_passes(self) -> None:
        """5-min signal, 10s after close → fresh (window=30s)."""
        now = datetime(2024, 6, 15, 18, 0, 10, tzinfo=UTC)
        kwargs = _base_kwargs(now_utc=now, timeframe="5 mins")
        kwargs["bar_close_time"] = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        gate = _make_gate()
        result = gate.evaluate(**kwargs)
        assert result.outcome == "accepted"

    def test_stale_signal_rejects(self) -> None:
        """5-min signal, 31s after close → stale (window=30s)."""
        now = datetime(2024, 6, 15, 18, 0, 31, tzinfo=UTC)
        kwargs = _base_kwargs(now_utc=now, timeframe="5 mins")
        kwargs["bar_close_time"] = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        gate = _make_gate()
        result = gate.evaluate(**kwargs)
        assert result.outcome == "rejected"
        assert result.gate_number == 4
        assert result.rejection_reason == "signal_stale"

    def test_daily_always_fresh(self) -> None:
        """Daily timeframe has no freshness window — always fresh."""
        now = datetime(2024, 6, 15, 23, 0, 0, tzinfo=UTC)
        kwargs = _base_kwargs(now_utc=now, timeframe="1 day")
        kwargs["bar_close_time"] = datetime(2024, 6, 14, 20, 0, 0, tzinfo=UTC)  # 27 hours old
        gate = _make_gate()
        result = gate.evaluate(**kwargs)
        assert result.outcome == "accepted"

    @pytest.mark.parametrize(
        ("timeframe", "window_seconds"),
        [
            ("1 min", 15),
            ("5 mins", 30),
            ("15 mins", 90),
            ("1 hour", 300),
            ("4 hours", 600),
        ],
    )
    def test_exact_boundary_passes(self, timeframe: str, window_seconds: int) -> None:
        """Signal at exactly the freshness window boundary passes (not >, so == passes)."""
        bar_close = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        now = bar_close + timedelta(seconds=window_seconds)
        kwargs = _base_kwargs(now_utc=now, timeframe=timeframe)
        kwargs["bar_close_time"] = bar_close
        gate = _make_gate()
        result = gate.evaluate(**kwargs)
        assert result.outcome == "accepted"

    @pytest.mark.parametrize(
        ("timeframe", "window_seconds"),
        [
            ("1 min", 15),
            ("5 mins", 30),
            ("15 mins", 90),
            ("1 hour", 300),
            ("4 hours", 600),
        ],
    )
    def test_one_second_past_boundary_rejects(self, timeframe: str, window_seconds: int) -> None:
        """Signal one second past the freshness window rejects."""
        bar_close = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
        now = bar_close + timedelta(seconds=window_seconds + 1)
        kwargs = _base_kwargs(now_utc=now, timeframe=timeframe)
        kwargs["bar_close_time"] = bar_close
        gate = _make_gate()
        result = gate.evaluate(**kwargs)
        assert result.outcome == "rejected"
        assert result.gate_number == 4


# ══════════════════════════════════════════════════════════════════════════════
# Gate 5: Static size cap
# ══════════════════════════════════════════════════════════════════════════════


class TestGate5StaticSizeCap:
    """Gate 5: per-strategy and global position size caps."""

    def test_within_caps_accepted(self) -> None:
        """Quantity within all caps → accepted."""
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(quantity=Decimal("10"), last_price=Decimal("150")))
        assert result.outcome == "accepted"
        assert result.final_quantity == Decimal("10")

    def test_exceeds_per_strategy_notional_truncated(self) -> None:
        """Quantity exceeds per-strategy notional cap → truncated.

        per_strategy_max_notional=25000, per_strategy_max_contracts=1000,
        max_position_size=500000, last_price=150
        → max qty by notional = 25000/150 = 166.666...
        → max qty by contracts = 1000
        → max qty by global = 500000/150 = 3333.33
        → ceiling = min(166.67, 1000, 3333.33) = 166.67
        Request 200 → truncated to 166.67.
        """
        gate = _make_gate(
            per_strategy_max_notional=25000,
            per_strategy_max_contracts=1000,
            max_position_size=500000,
        )
        result = gate.evaluate(**_base_kwargs(quantity=Decimal("200"), last_price=Decimal("150")))
        assert result.outcome == "truncated"
        assert result.gate_number == 5
        expected_max = Decimal("25000") / Decimal("150")
        assert result.final_quantity == expected_max

    def test_exceeds_per_strategy_contracts_truncated(self) -> None:
        """Quantity exceeds per-strategy contract cap → truncated.

        per_strategy_max_contracts=50, request 80 → truncated to 50.
        """
        gate = _make_gate(per_strategy_max_contracts=50)
        result = gate.evaluate(**_base_kwargs(quantity=Decimal("80"), last_price=Decimal("10")))
        assert result.outcome == "truncated"
        assert result.final_quantity == Decimal("50")

    def test_global_cap_more_restrictive(self) -> None:
        """Global cap more restrictive than per-strategy → uses global.

        max_position_size=1500, last_price=150 → max 10
        per_strategy_max_notional=25000 → max 166
        Request 50 → truncated to 10 (global wins).
        """
        gate = _make_gate(max_position_size=1500)
        result = gate.evaluate(**_base_kwargs(quantity=Decimal("50"), last_price=Decimal("150")))
        assert result.outcome == "truncated"
        assert result.final_quantity == Decimal("10")

    def test_truncated_to_zero_path_safety_net(self) -> None:
        """The truncated_to_zero path is a safety net for extreme configs.

        With positive last_price and config-validated caps (>=1 for contracts,
        >0 for USD), the ceiling is always positive. This test verifies the
        Gate 5 truncation logic works correctly with tight caps.
        """
        # per_strategy_max_notional=100, last_price=150 → max qty ≈ 0.667
        # per_strategy_max_contracts=100, max_position_size=50000
        # Request 10 shares at $150 = $1500 → truncated to 0.667
        gate = _make_gate(per_strategy_max_notional=100)
        result = gate.evaluate(**_base_kwargs(quantity=Decimal("10"), last_price=Decimal("150")))
        assert result.outcome == "truncated"
        assert result.gate_number == 5
        expected = Decimal("100") / Decimal("150")
        assert result.final_quantity == expected

    def test_all_arithmetic_decimal(self) -> None:
        """Verify final_quantity is Decimal type."""
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(quantity=Decimal("10")))
        assert isinstance(result.final_quantity, Decimal)


# ══════════════════════════════════════════════════════════════════════════════
# Gate 6: Portfolio concentration
# ══════════════════════════════════════════════════════════════════════════════


def _ledger(**quantities: int) -> VirtualLedger:
    """Positions of strategy ``s1`` bought at $150."""
    ledger = VirtualLedger()
    for perm_id, (symbol, quantity) in enumerate(quantities.items(), start=1):
        ledger.on_fill(
            strategy_name="s1",
            symbol=symbol,
            fill_qty=Decimal(quantity),
            fill_price=Decimal("150"),
            perm_id=perm_id,
            timestamp=datetime(2024, 6, 15, 14, 0, tzinfo=UTC),
        )
    return ledger


def _working(
    action: str,
    quantity: float,
    *,
    symbol: str = "AAPL",
    strategy: str = "test_strat",
    filled: float = 0,
    parent: int | None = 0,
    price: float = 150.0,
) -> AuditedOrder:
    return AuditedOrder(
        order_id=1,
        perm_id=None,
        strategy_name=strategy,
        symbol=symbol,
        action=action,
        quantity=quantity,
        filled_qty=filled,
        status="SUBMITTED",
        parent_id=parent,
        limit_price=price,
        aux_price=None,
        order_type="LMT",
        timeframe="1 day",
    )


class TestGate6Concentration:
    """Gate 6: one symbol's exposure compared with account equity."""

    def test_within_concentration_limit_passes(self) -> None:
        """(90 + 10) * 150 = 15,000 is exactly 30% of 50,000."""
        gate = _make_gate(equity=Decimal("50000"))
        result = gate.evaluate(**_base_kwargs(virtual_ledger=_ledger(AAPL=90, MSFT=200)))
        assert result.outcome == "accepted"

    def test_above_concentration_limit_rejected(self) -> None:
        """(91 + 10) * 150 = 15,150 is above 30% of 50,000."""
        gate = _make_gate(equity=Decimal("50000"))
        result = gate.evaluate(**_base_kwargs(virtual_ledger=_ledger(AAPL=91, MSFT=200)))
        assert (result.outcome, result.gate_number) == ("rejected", 6)
        assert result.rejection_reason == "concentration_limit, already used by s1"

    def test_the_first_position_is_allowed(self) -> None:
        """It used to count as 100% of the portfolio."""
        gate = _make_gate(equity=Decimal("50000"))
        assert gate.evaluate(**_base_kwargs(virtual_ledger=VirtualLedger())).outcome == "accepted"

    def test_a_short_position_counts_as_exposure(self) -> None:
        gate = _make_gate(equity=Decimal("50000"))
        result = gate.evaluate(**_base_kwargs(virtual_ledger=_ledger(AAPL=-95)))
        assert result.rejection_reason == "concentration_limit, already used by s1"

    @pytest.mark.parametrize("equity", [None, Decimal("0"), Decimal("-5")])
    def test_unknown_equity_rejects_opening(self, equity: Decimal | None) -> None:
        result = _make_gate(equity=equity).evaluate(**_base_kwargs())
        assert (result.gate_number, result.rejection_reason) == (6, "equity_unknown")

    def test_working_entries_of_every_strategy_count(self) -> None:
        gate = _make_gate(equity=Decimal("50000"))
        orders = [_working("BUY", 60), _working("BUY", 60, strategy="other", filled=20)]
        result = gate.evaluate(**_base_kwargs(working_orders=orders))
        assert result.rejection_reason == "concentration_limit, already used by other"

    @pytest.mark.parametrize(
        "order",
        [
            _working("BUY", 100, symbol="MSFT"),
            _working("SELL", 80, strategy="s1"),
            _working("BUY", 100, filled=100),
            _working("BUY", 100, parent=7),
        ],
        ids=["another symbol", "an exit", "already filled", "a stop or target"],
    )
    def test_orders_that_add_no_exposure_do_not_count(self, order: AuditedOrder) -> None:
        gate = _make_gate(equity=Decimal("50000"))
        result = gate.evaluate(**_base_kwargs(virtual_ledger=_ledger(AAPL=80), working_orders=[order]))
        assert result.outcome == "accepted"

    def test_no_equity_provider_passes(self) -> None:
        """Like the other optional sources, a gate without one is off."""
        assert _make_gate().evaluate(**_base_kwargs(virtual_ledger=_ledger(AAPL=10_000))).outcome == "accepted"


class TestExitsAndHalt:
    """Reducing and closing must stay possible, whatever stops new risk."""

    def test_exit_skips_the_gates_that_limit_new_risk(self) -> None:
        gate = _make_gate(equity=None, halted=True, capital_checker=_MockCapitalChecker(has_capital=False))
        result = gate.evaluate(
            **_base_kwargs(
                now_utc=datetime(2024, 6, 14, 19, 57, tzinfo=UTC),  # 15:57 in New York
                quantity=Decimal("5000"),
                limit_price=Decimal("100"),
                stop_loss_price=None,
                take_profit_price=None,
                is_exit_order=True,
            )
        )
        assert result.outcome == "accepted"
        assert result.final_quantity == Decimal("5000")

    def test_exit_still_obeys_kill_switch_and_hours(self) -> None:
        exit_order = _base_kwargs(is_exit_order=True)
        assert _make_gate(kill_switch_set=True).evaluate(**exit_order).gate_number == 1
        assert _make_gate(rth_checker=_MockRTHChecker(within_rth=False)).evaluate(**exit_order).gate_number == 2

    def test_halt_rejects_opening(self) -> None:
        result = _make_gate(halted=True).evaluate(**_base_kwargs())
        assert (result.gate_number, result.rejection_reason) == (1, "daily_halt_active")

    def test_a_strategy_that_may_not_enter_can_still_close(self) -> None:
        asked: list[str] = []

        def block(name: str) -> str:
            asked.append(name)
            return "the strategy is paused"

        gate, entry = _make_gate(entry_block=block), _base_kwargs()
        result = gate.evaluate(**entry)
        assert (result.outcome, result.gate_number) == ("rejected", 1)
        assert result.rejection_reason == "the strategy is paused"
        assert asked == [entry["strategy_name"]]
        assert gate.evaluate(**_base_kwargs(is_exit_order=True)).outcome == "accepted"
        assert _make_gate(entry_block=lambda _name: None).evaluate(**entry).outcome == "accepted"


class TestOrdersBeforeTheOpen:
    """Gate 2 and Gate 8 for orders sent before 09:30."""

    @pytest.mark.parametrize(("trading_day", "outcome"), [(True, "accepted"), (False, "rejected")])
    def test_allowed_only_on_a_trading_day(self, trading_day: bool, outcome: str) -> None:
        checker = _MockRTHChecker(within_rth=False)
        checker.opens_later_today = lambda _symbol, _now: trading_day  # type: ignore[attr-defined]
        gate = _make_gate(rth_checker=checker)
        assert gate.evaluate(**_base_kwargs(for_todays_open=True)).outcome == outcome
        assert gate.evaluate(**_base_kwargs()).outcome == "rejected", "other orders wait for the open"

    @pytest.mark.parametrize(
        ("action", "limit", "outcome"),
        [
            ("BUY", "153", "accepted"),
            ("BUY", "153.01", "rejected"),
            ("BUY", "100", "accepted"),
            ("SELL", "147", "accepted"),
            ("SELL", "146.99", "rejected"),
            ("SELL", "200", "accepted"),
        ],
    )
    def test_only_a_worse_price_is_limited(self, action: str, limit: str, outcome: str) -> None:
        kwargs = _base_kwargs(limit_price=Decimal(limit), for_todays_open=True) | {"action": action}
        assert _make_gate(entry_collar_pct=2.0).evaluate(**kwargs).outcome == outcome


# ══════════════════════════════════════════════════════════════════════════════
# Gate 7: Capital reservation
# ══════════════════════════════════════════════════════════════════════════════


class _MockCapitalChecker:
    """Mock capital checker that returns a fixed result."""

    def __init__(self, has_capital: bool) -> None:
        self._has_capital = has_capital
        self.called = False
        self.last_strategy: str | None = None
        self.last_notional: Decimal | None = None

    def check(self, strategy_name: str, notional: Decimal) -> bool:
        self.called = True
        self.last_strategy = strategy_name
        self.last_notional = notional
        return self._has_capital


class TestGate7CapitalReservation:
    """Gate 7: capital reservation via injectable protocol."""

    def test_stub_always_passes(self) -> None:
        """No capital checker injected → pass (stub)."""
        gate = _make_gate(capital_checker=None)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "accepted"

    def test_checker_returns_true_passes(self) -> None:
        checker = _MockCapitalChecker(has_capital=True)
        gate = _make_gate(capital_checker=checker)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "accepted"
        assert checker.called

    def test_checker_returns_false_rejects(self) -> None:
        checker = _MockCapitalChecker(has_capital=False)
        gate = _make_gate(capital_checker=checker)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "rejected"
        assert result.gate_number == 7
        assert result.rejection_reason == "insufficient_capital"

    def test_working_entries_use_capital(self) -> None:
        """Only this strategy's entries count, for what is still unfilled."""
        checker = _MockCapitalChecker(has_capital=True)
        orders = [_working("BUY", 30, filled=10, symbol="MSFT", price=200), _working("BUY", 50, strategy="other")]
        _make_gate(capital_checker=checker).evaluate(**_base_kwargs(working_orders=orders))
        assert checker.last_notional == Decimal("10") * 150 + Decimal("20") * 200


# ══════════════════════════════════════════════════════════════════════════════
# Gate 8: Price cap
# ══════════════════════════════════════════════════════════════════════════════


class TestGate8PriceCap:
    """Gate 8: entry limit price within 0.5% of last_price."""

    def test_entry_limit_within_cap_passes(self) -> None:
        """Limit price within 0.5% of last_price → pass."""
        gate = _make_gate()
        # last_price=150, 0.5% = 0.75. limit_price=150.50 → deviation=0.50 < 0.75
        result = gate.evaluate(
            **_base_kwargs(
                limit_price=Decimal("150.50"),
                last_price=Decimal("150"),
            )
        )
        assert result.outcome == "accepted"

    def test_entry_limit_exceeding_cap_rejects(self) -> None:
        """Limit price exceeding 0.5% of last_price → reject."""
        gate = _make_gate()
        # last_price=150, 0.5% = 0.75. limit_price=151.00 → deviation=1.00 > 0.75
        result = gate.evaluate(
            **_base_kwargs(
                limit_price=Decimal("151.00"),
                last_price=Decimal("150"),
            )
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 8
        assert result.rejection_reason == "price_cap_exceeded"

    def test_market_order_exempt(self) -> None:
        """Market order (limit_price=None) → pass (exempt)."""
        gate = _make_gate()
        result = gate.evaluate(**_base_kwargs(limit_price=None))
        assert result.outcome == "accepted"

    def test_exit_order_exempt(self) -> None:
        """Exit order with limit price → pass (exempt from price cap)."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                limit_price=Decimal("200"),
                last_price=Decimal("150"),
                is_exit_order=True,
            )
        )
        assert result.outcome == "accepted"


# ══════════════════════════════════════════════════════════════════════════════
# Gate 9: Bracket check
# ══════════════════════════════════════════════════════════════════════════════


class TestGate9BracketCheck:
    """Gate 9: mandatory bracket attachment."""

    def test_mandatory_with_sl_tp_passes(self) -> None:
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=Decimal("145"),
                take_profit_price=Decimal("160"),
            )
        )
        assert result.outcome == "accepted"

    def test_mandatory_missing_sl_rejects(self) -> None:
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=None,
                take_profit_price=Decimal("160"),
            )
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 9
        assert result.rejection_reason == "missing_brackets"

    def test_mandatory_missing_tp_rejects(self) -> None:
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=Decimal("145"),
                take_profit_price=None,
            )
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 9

    def test_mandatory_missing_both_rejects(self) -> None:
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=None,
                take_profit_price=None,
            )
        )
        assert result.outcome == "rejected"
        assert result.gate_number == 9

    def test_exempt_skips_check(self) -> None:
        """EXEMPT policy → pass even with missing brackets."""
        gate = _make_gate()
        result = gate.evaluate(
            **_base_kwargs(
                bracket_policy=BracketPolicy.EXEMPT,
                stop_loss_price=None,
                take_profit_price=None,
            )
        )
        assert result.outcome == "accepted"


# ══════════════════════════════════════════════════════════════════════════════
# Gate 10: Rate limiter advisory
# ══════════════════════════════════════════════════════════════════════════════


class _MockRateLimiter:
    """Mock rate limiter with configurable pending_count."""

    def __init__(self, pending: int) -> None:
        self._pending = pending

    @property
    def pending_count(self) -> int:
        return self._pending


class TestGate10RateLimiter:
    """Gate 10: rate limiter advisory check — always passes."""

    def test_with_capacity_passes(self) -> None:
        limiter = _MockRateLimiter(pending=0)
        gate = _make_gate(rate_limiter=limiter)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "accepted"

    def test_high_backpressure_still_passes(self) -> None:
        """High backpressure → log WARNING but still pass."""
        limiter = _MockRateLimiter(pending=30)
        gate = _make_gate(rate_limiter=limiter, rate_limiter_queue_depth_threshold=25)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "accepted"

    def test_high_backpressure_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Verify WARNING log on backpressure."""
        limiter = _MockRateLimiter(pending=30)
        gate = _make_gate(rate_limiter=limiter, rate_limiter_queue_depth_threshold=25)
        with caplog.at_level(logging.WARNING):
            gate.evaluate(**_base_kwargs())
        assert any("backpressure" in r.message for r in caplog.records)

    def test_no_limiter_passes(self) -> None:
        """No rate limiter → pass (no advisory check)."""
        gate = _make_gate(rate_limiter=None)
        result = gate.evaluate(**_base_kwargs())
        assert result.outcome == "accepted"


# ══════════════════════════════════════════════════════════════════════════════
# Gate sequencing: first rejection terminates
# ══════════════════════════════════════════════════════════════════════════════


class TestGateSequencing:
    """Verify first rejection terminates — no subsequent gates evaluated."""

    def test_gate1_blocks_gate2(self) -> None:
        """Kill switch set + RTH checker that would reject → gate 1 wins."""
        checker = _MockRTHChecker(within_rth=False)
        gate = _make_gate(kill_switch_set=True, rth_checker=checker)
        result = gate.evaluate(**_base_kwargs())
        assert result.gate_number == 1
        assert not checker.called  # Gate 2 never evaluated

    def test_gate2_blocks_gate9(self) -> None:
        """RTH rejection prevents gate 9 from being evaluated."""
        checker = _MockRTHChecker(within_rth=False)
        gate = _make_gate(rth_checker=checker)
        result = gate.evaluate(
            **_base_kwargs(
                allow_outside_rth=False,
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=None,  # Would fail gate 9
            )
        )
        assert result.gate_number == 2  # Gate 9 never reached


# ══════════════════════════════════════════════════════════════════════════════
# T2-4 coverage: Gate 5 truncated_to_zero safety net
# ══════════════════════════════════════════════════════════════════════════════


class TestGate5TruncatedToZeroSafetyNet:
    """Coverage for the Gate 5 truncated_to_zero rejection path.

    This path fires when static caps produce a ceiling that is positive
    but so small that it effectively rounds to zero. Under normal config
    validation (per_strategy_max_contracts >= 1, USD caps > 0) and any
    positive last_price, the ceiling is always > 0 — so this is a
    defensive safety net.

    To exercise it, we set per_strategy_max_notional so low that
    (max_notional / last_price) < requested quantity, but the ceiling
    is still positive. The truncation reduces to the ceiling, which is
    small but non-zero — so we verify the truncation path works with
    extreme (but valid) configs.

    For the actual truncated_to_zero branch where ceiling <= 0 to fire,
    we'd need last_price to be zero or negative, which is blocked by
    submit_signal() validation. We document this as a safety net.
    """

    def test_extreme_truncation_with_tiny_notional_cap(self) -> None:
        """Extremely tight notional cap → heavy truncation (ceiling still > 0).

        per_strategy_max_notional=1.0, last_price=1000.0
        → ceiling = 1.0 / 1000.0 = 0.001 (positive but tiny)
        → quantity=100 truncated to 0.001 (Gate 5 truncated, not zero)
        """
        gate = _make_gate(
            per_strategy_max_notional=1.0,
            per_strategy_max_contracts=10000,
            max_position_size=500000,
        )
        result = gate.evaluate(
            **_base_kwargs(
                quantity=Decimal("100"),
                last_price=Decimal("1000"),
            )
        )
        assert result.outcome == "truncated"
        assert result.gate_number == 5
        expected_ceiling = Decimal("1") / Decimal("1000")
        assert result.final_quantity == expected_ceiling
        assert result.final_quantity > _ZERO

    def test_truncation_selects_most_restrictive_ceiling(self) -> None:
        """When all three caps disagree, the most restrictive ceiling wins.

        per_strategy_max_notional=500 → 500/100 = 5.0
        per_strategy_max_contracts=3       → 3.0
        max_position_size=200          → 200/100 = 2.0  ← wins
        """
        gate = _make_gate(
            per_strategy_max_notional=500,
            per_strategy_max_contracts=3,
            max_position_size=200,
        )
        result = gate.evaluate(
            **_base_kwargs(
                quantity=Decimal("100"),
                last_price=Decimal("100"),
            )
        )
        assert result.outcome == "truncated"
        assert result.gate_number == 5
        assert result.final_quantity == Decimal("2")


# ══════════════════════════════════════════════════════════════════════════════
# Stop entries
# ══════════════════════════════════════════════════════════════════════════════


def _waiting(
    order_type: str, action: str, level: float, limit: float | None, *, parent: int | None = 0
) -> AuditedOrder:
    return replace(_working(action, 10, parent=parent), order_type=order_type, aux_price=level, limit_price=limit)


class _LowPrice:
    """The market is far below the level, which must not lower what a waiting entry counts for."""

    def get_last_price(self, symbol: str) -> Decimal:
        return Decimal(100)


@pytest.mark.parametrize(
    ("order", "value"),
    [
        (_waiting("STP LMT", "BUY", 150, 153), "1530"),
        (_waiting("STP", "BUY", 150, None), "1575"),  # the level and 5% reserve
        (_waiting("STP", "SELL", 150, None), "1500"),
        (_waiting("STP LMT", "SELL", 150, 147), "1500"),
    ],
)
def test_what_a_waiting_stop_entry_counts_for(order: AuditedOrder, value: str) -> None:
    gate = _make_gate(price_provider=_LowPrice())
    assert gate.pending_exposure([order], None) == {("test_strat", "AAPL"): Decimal(value)}


def test_a_stop_loss_of_an_entry_adds_nothing() -> None:
    stop_loss = _waiting("STP", "SELL", 145, None, parent=1)
    assert _make_gate().pending_exposure([stop_loss], None) == {}


@pytest.mark.parametrize(("limit", "cost"), [("153", "153"), (None, "157.5")])
def test_gate_5_sizes_a_stop_entry_by_what_it_can_cost(limit: str | None, cost: str) -> None:
    gate = _make_gate(max_position_size=1530, entry_stop_limit_pct=2.0 if limit else None)
    result = gate.evaluate(
        **_base_kwargs(
            quantity=Decimal(20),
            last_price=Decimal(100),
            limit_price=None if limit is None else Decimal(limit),
            entry_stop=Decimal(150),
        )
    )
    assert (result.outcome, result.gate_number) == ("truncated", 5)
    assert result.final_quantity == Decimal(1530) / Decimal(cost)
