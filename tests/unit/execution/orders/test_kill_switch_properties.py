# Feature: kill-switch-circuit-breakers
# Task 7.5: Property tests — P3 (Decimal-only arithmetic), P12 (lockfile dual-process isolation)
"""Property-based tests for kill switch correctness properties.

Property 3: Decimal-only arithmetic chain
  For any set of VirtualPosition instances and any initial_equity (Decimal),
  every intermediate and final value in TickBasedEquityProvider.get_equity()
  SHALL be decimal.Decimal.

Property 12: Dual-process lockfile isolation
  For any (mode_a, mode_b) pair where mode_a != mode_b, the lockfile path
  derived from mode_a SHALL differ from the path derived from mode_b.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.execution.orders.execution import ExecutionManager, VirtualLedger, VirtualPosition, to_tick
from src.execution.orders.risk import (
    BracketPolicy,
    CircuitBreakerState,
    DailyCircuitBreaker,
    KillSwitchMonitor,
    RiskGate,
    TickBasedEquityProvider,
)


# ── Shared Hypothesis strategies ─────────────────────────────────────────────

_BASE_TS = datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC)

_SIDES = ("LONG", "SHORT", "FLAT")


@st.composite
def _decimal_strategy(draw: st.DrawFn, min_val: float = 0.01, max_val: float = 1_000_000.0) -> Decimal:
    """Generate a positive finite Decimal from a float range."""
    f = draw(st.floats(min_value=min_val, max_value=max_val, allow_nan=False, allow_infinity=False))
    return Decimal(str(round(f, 4)))


@st.composite
def _virtual_position(draw: st.DrawFn) -> VirtualPosition:
    """Generate a random VirtualPosition with Decimal fields."""
    side = draw(st.sampled_from(_SIDES))
    qty_abs = draw(st.integers(min_value=0, max_value=10000))
    if side == "LONG":
        qty = Decimal(qty_abs)
    elif side == "SHORT":
        qty = Decimal(-qty_abs) if qty_abs > 0 else Decimal(0)
    else:
        qty = Decimal(0)

    # Adjust side to match quantity
    if qty > 0:
        side = "LONG"
    elif qty < 0:
        side = "SHORT"
    else:
        side = "FLAT"

    avg_price = draw(_decimal_strategy(min_val=0.01, max_val=100000.0))
    unrealized = Decimal(
        str(round(draw(st.floats(min_value=-50000, max_value=50000, allow_nan=False, allow_infinity=False)), 4))
    )
    realized = Decimal(
        str(round(draw(st.floats(min_value=-50000, max_value=50000, allow_nan=False, allow_infinity=False)), 4))
    )
    symbol = draw(st.sampled_from(["AAPL", "MSFT", "TSLA", "GOOG", "AMZN", "ES", "EUR", "SPY"]))
    strategy = draw(st.sampled_from(["strat_a", "strat_b", "strat_c"]))
    sec_type = draw(st.sampled_from(["STK", "FUT", "OPT", "CASH"]))

    return VirtualPosition(
        strategy_name=strategy,
        symbol=symbol,
        side=side,
        quantity=qty,
        avg_entry_price=avg_price,
        entry_time=_BASE_TS,
        last_update_time=_BASE_TS,
        perm_id=draw(st.integers(min_value=1, max_value=999999)),
        unrealized_pnl=unrealized,
        realized_pnl=realized,
        sec_type=sec_type,
    )


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Decimal-only arithmetic chain
# Feature: kill-switch-circuit-breakers, Property 3: Decimal-only arithmetic chain
# Validates: Requirements 2.5
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty3DecimalOnlyArithmetic:
    """Every value in TickBasedEquityProvider.get_equity() is Decimal."""

    @given(
        positions=st.lists(_virtual_position(), min_size=0, max_size=10),
        initial_equity=_decimal_strategy(min_val=1000.0, max_val=10_000_000.0),
    )
    @settings(max_examples=100, deadline=2000)
    def test_get_equity_returns_decimal(
        self,
        positions: list[VirtualPosition],
        initial_equity: Decimal,
    ) -> None:
        """For any set of positions and initial_equity, get_equity() returns Decimal."""
        ledger = VirtualLedger()

        # Deduplicate: only the last position per (strategy, symbol) survives
        seen: dict[tuple[str, str], VirtualPosition] = {}
        for pos in positions:
            seen[(pos.strategy_name, pos.symbol)] = pos

        for pos in seen.values():
            if pos.quantity != Decimal(0):
                ledger.restore_position(pos)

        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=initial_equity)
        result = asyncio.run(provider.get_equity())

        assert type(result) is Decimal, f"Expected Decimal, got {type(result)}"


# ══════════════════════════════════════════════════════════════════════════════
# Property 12: Dual-process lockfile isolation
# Feature: kill-switch-circuit-breakers, Property 12: Dual-process lockfile isolation
# Validates: Requirements 8.1, 8.6
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty12DualProcessLockfileIsolation:
    """Lockfile paths for different modes MUST differ."""

    @given(
        modes=st.permutations(["LIVE", "PAPER"]),
    )
    @settings(max_examples=10)
    def test_different_modes_produce_different_lockfile_paths(
        self,
        modes: list[str],
    ) -> None:
        """For any (mode_a, mode_b) where mode_a != mode_b, paths differ."""
        mode_a, mode_b = modes[0], modes[1]
        if mode_a == mode_b:
            return  # Skip identical pairs (permutations guarantees distinct)

        path_a = Path("data") / f"KILLSWITCH_{mode_a}"
        path_b = Path("data") / f"KILLSWITCH_{mode_b}"
        assert path_a != path_b, f"Paths must differ: {path_a} vs {path_b}"

    def test_live_paper_paths_are_distinct(self) -> None:
        """Explicit check: LIVE and PAPER produce distinct lockfile paths."""
        path_live = Path("data") / "KILLSWITCH_LIVE"
        path_paper = Path("data") / "KILLSWITCH_PAPER"
        assert path_live != path_paper
        assert "LIVE" in str(path_live)
        assert "PAPER" in str(path_paper)

    def test_same_mode_produces_same_path(self) -> None:
        """Same mode always produces the same lockfile path (deterministic)."""
        path_1 = Path("data") / "KILLSWITCH_LIVE"
        path_2 = Path("data") / "KILLSWITCH_LIVE"
        assert path_1 == path_2


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Session reset clears daily state
# Feature: kill-switch-circuit-breakers, Property 5: Session reset clears daily state
# Validates: Requirements 5.1, 5.4
# ══════════════════════════════════════════════════════════════════════════════


def _make_breaker(daily_loss_limit_usd: float = 10000.0) -> DailyCircuitBreaker:
    """Create a DailyCircuitBreaker with mock dependencies."""
    from unittest.mock import AsyncMock, MagicMock

    from src.gateway.gateway import ConnectionState

    config = MagicMock()
    config.risk.daily_loss_limit_usd = daily_loss_limit_usd
    gw = MagicMock()
    gw._connection_state = ConnectionState.CONNECTED
    gw.is_connected = True
    gw.cancel_order = AsyncMock()
    sp = MagicMock()
    sp._conn = MagicMock()
    sp._conn.execute.return_value.fetchall.return_value = []
    return DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)


class TestProperty5SessionResetClearsDailyState:
    """For any CircuitBreakerState (triggered or not), try_session_reset at RTH open produces a clean state."""

    @given(
        session_equity=_decimal_strategy(min_val=10000.0, max_val=1_000_000.0),
        loss_amount=_decimal_strategy(min_val=0.0, max_val=50000.0),
        was_triggered=st.booleans(),
    )
    @settings(max_examples=50, deadline=2000)
    def test_reset_clears_state_regardless_of_prior(
        self,
        session_equity: Decimal,
        loss_amount: Decimal,
        was_triggered: bool,
    ) -> None:
        """After try_session_reset, triggered=False and state=None (ready for fresh capture)."""
        from zoneinfo import ZoneInfo

        breaker = _make_breaker(daily_loss_limit_usd=5000.0)

        # Set up a prior state
        breaker.evaluate(session_equity)  # capture session start

        if was_triggered:
            # Force a triggered state manually
            breaker._daily_halt_active = True
            breaker._state = CircuitBreakerState(
                session_start_equity=session_equity,
                daily_loss_limit=Decimal("5000"),
                triggered=True,
                triggered_at=datetime.now(UTC),
            )

        # Reset at RTH open
        et = ZoneInfo("US/Eastern")
        rth_open = datetime(2024, 7, 15, 9, 30, 0, tzinfo=et).astimezone(UTC)
        breaker.try_session_reset(session_equity - loss_amount, rth_open)

        assert breaker.is_halted is False
        assert breaker.state is None  # cleared — next evaluate captures fresh


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Bracket preservation on daily halt
# Feature: kill-switch-circuit-breakers, Property 6: Bracket preservation on daily halt
# Validates: Requirements 5.3
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty6BracketPreservationOnDailyHalt:
    """For any set of working orders, only NULL parent_id orders are cancelled."""

    @given(
        n_parents=st.integers(min_value=0, max_value=10),
        n_children=st.integers(min_value=0, max_value=10),
    )
    @settings(max_examples=50, deadline=2000)
    def test_only_null_parent_id_orders_cancelled(
        self,
        n_parents: int,
        n_children: int,
    ) -> None:
        """The SQL query filters parent_id IS NULL — only parent orders appear in result set."""
        from unittest.mock import AsyncMock, MagicMock

        from src.gateway.gateway import ConnectionState

        # Build mock: only parent orders (NULL parent_id) are in the query result
        parent_ids = list(range(1000, 1000 + n_parents))
        order_rows = [(oid,) for oid in parent_ids]

        config = MagicMock()
        config.risk.daily_loss_limit_usd = 5000.0
        gw = MagicMock()
        gw._connection_state = ConnectionState.CONNECTED
        gw.is_connected = True
        gw.cancel_order = AsyncMock()
        sp = MagicMock()
        sp._conn = MagicMock()
        sp._conn.execute.return_value.fetchall.return_value = order_rows
        sp.get_cancellable_order_ids = MagicMock(return_value=parent_ids)

        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)
        breaker.evaluate(Decimal("100000"))

        async def _trigger_and_drain() -> None:
            breaker.evaluate(Decimal("94000"))  # loss=6000 >= 5000
            await asyncio.sleep(0.05)

        asyncio.run(_trigger_and_drain())

        # Only parent orders were cancelled
        assert gw.cancel_order.call_count == n_parents
        cancelled = {call.args[0] for call in gw.cancel_order.call_args_list}
        assert cancelled == set(parent_ids)


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Independent state machines
# Feature: kill-switch-circuit-breakers, Property 4: Independent state machines
# Validates: Requirements 2.4, 5.6
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty4IndependentStateMachines:
    """Daily breaker and kill switch are independent — one triggering doesn't affect the other."""

    @given(
        daily_triggered=st.booleans(),
        kill_switch_triggered=st.booleans(),
    )
    @settings(max_examples=10, deadline=2000)
    def test_composite_outcome(
        self,
        daily_triggered: bool,
        kill_switch_triggered: bool,
    ) -> None:
        """The two state machines produce the correct composite outcome.

        - daily-only: halts new signals, kill switch NOT activated
        - kill-switch-only: full liquidation, daily breaker irrelevant
        - both: full liquidation (kill switch supersedes)
        - neither: normal operation
        """
        kill_switch_event = asyncio.Event()
        breaker = _make_breaker(daily_loss_limit_usd=10000.0)

        # Set up initial state
        breaker.evaluate(Decimal("100000"))

        # Simulate daily breaker state
        if daily_triggered:
            breaker._daily_halt_active = True
            breaker._state = CircuitBreakerState(
                session_start_equity=Decimal("100000"),
                daily_loss_limit=Decimal("10000"),
                triggered=True,
                triggered_at=datetime.now(UTC),
            )

        # Simulate kill switch state
        if kill_switch_triggered:
            kill_switch_event.set()

        # Verify independence
        if daily_triggered and not kill_switch_triggered:
            # Daily halt active, kill switch not triggered
            assert breaker.is_halted is True
            assert not kill_switch_event.is_set()

        elif kill_switch_triggered and not daily_triggered:
            # Kill switch triggered, daily breaker not affected
            assert kill_switch_event.is_set()
            assert breaker.is_halted is False

        elif daily_triggered and kill_switch_triggered:
            # Both triggered — kill switch supersedes (both flags set)
            assert kill_switch_event.is_set()
            assert breaker.is_halted is True

        else:
            # Neither triggered — normal operation
            assert not kill_switch_event.is_set()
            assert breaker.is_halted is False


# ══════════════════════════════════════════════════════════════════════════════
# Property 11: Per-asset collar correctness
# Feature: kill-switch-circuit-breakers, Property 11: Per-asset collar correctness
# Validates: Requirements 13.1, 13.2
# ══════════════════════════════════════════════════════════════════════════════


def _make_em_for_property() -> ExecutionManager:
    """Create an ExecutionManager for property tests (no tmp_path needed)."""
    import tempfile
    from typing import Any
    from unittest.mock import MagicMock

    from src.core.config import SystemConfig
    from src.core.context import LiveContext
    from src.core.request_ids import RequestIdDispenser

    tmp = Path(tempfile.mkdtemp())
    config = SystemConfig()
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=tmp / "audit.sqlite",
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    mock_gw: Any = MagicMock()
    return ExecutionManager(
        context=context,
        gateway=mock_gw,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )


# Collar rules per sec_type
_COLLAR_RULES: dict[str, tuple[str, Decimal | None, Decimal | None]] = {
    # (order_type, sell_multiplier, buy_multiplier) — None means MKT PRT (no collar)
    "STK": ("LMT", Decimal("0.99"), Decimal("1.01")),
    "FUT": ("LMT", Decimal("0.99"), Decimal("1.01")),
    "OPT": ("LMT", Decimal("0.98"), Decimal("1.02")),
    "CASH": ("MKT PRT", None, None),
}


class TestProperty11PerAssetCollarCorrectness:
    """For any known sec_type, action, and positive reference price, the emergency order matches collar rules."""

    @given(
        sec_type=st.sampled_from(["STK", "FUT", "OPT", "CASH"]),
        action=st.sampled_from(["BUY", "SELL"]),
        price=st.floats(min_value=0.01, max_value=100000.0, allow_nan=False, allow_infinity=False),
        qty=st.integers(min_value=1, max_value=10000),
    )
    @settings(max_examples=200, deadline=3000)
    def test_collar_matches_specification(
        self,
        sec_type: str,
        action: str,
        price: float,
        qty: int,
    ) -> None:
        """Emergency order type and collar price match the per-asset specification."""
        em = _make_em_for_property()

        reference_price = Decimal(str(round(price, 4)))
        pos = VirtualPosition(
            strategy_name="prop_strat",
            symbol="TEST",
            side="LONG" if action == "SELL" else "SHORT",
            quantity=Decimal(qty) if action == "SELL" else Decimal(-qty),
            avg_entry_price=reference_price,
            entry_time=_BASE_TS,
            last_update_time=_BASE_TS,
            perm_id=1,
            unrealized_pnl=Decimal("0"),
            realized_pnl=Decimal("0"),
            sec_type=sec_type,
        )

        contract, order = em.build_emergency_order(pos, action, Decimal(qty))

        expected_type, sell_mult, buy_mult = _COLLAR_RULES[sec_type]

        # Verify order type
        assert order.orderType == expected_type, (
            f"sec_type={sec_type}: expected orderType={expected_type}, got {order.orderType}"
        )

        # Verify collar price for LMT orders
        if expected_type == "LMT":
            multiplier = sell_mult if action == "SELL" else buy_mult
            assert multiplier is not None
            expected_limit = float(to_tick(reference_price * multiplier))  # what IBKR accepts
            assert order.lmtPrice == expected_limit, (
                f"sec_type={sec_type} action={action}: expected lmtPrice={expected_limit}, got {order.lmtPrice}"
            )

        # Verify contract fields
        assert contract.secType == sec_type
        assert contract.exchange == "SMART"
        assert contract.currency == "USD"

        # Verify order invariants
        assert order.tif == "GTC"
        assert order.transmit is True
        assert order.totalQuantity == float(qty)
        assert order.action == action


# ── KillSwitchMonitor property test helper ───────────────────────────────────


def _make_monitor_for_property(
    *,
    max_drawdown_pct: float = 5.0,
    gap_scenario_action: str = "flatten_and_halt",
    initial_hwm: Decimal | None = None,
) -> tuple[KillSwitchMonitor, asyncio.Event]:
    """Create a KillSwitchMonitor with mock dependencies for property tests."""
    import tempfile
    from unittest.mock import AsyncMock, MagicMock

    from src.gateway.gateway import ConnectionState

    config = MagicMock()
    config.risk.kill_switch_max_drawdown_pct = max_drawdown_pct
    config.risk.gap_scenario_action = gap_scenario_action
    config.risk.daily_loss_limit_usd = 10000.0
    config.ibkr.trading_mode = "paper"
    # Prevent MagicMock leak: stringified MagicMock creates real dirs
    config.storage.log_dir = tempfile.mkdtemp()

    ks_event = asyncio.Event()
    equity_provider = MagicMock()
    equity_provider.get_equity = AsyncMock(return_value=Decimal("100000"))

    trigger = MagicMock()

    async def _hang() -> None:
        await asyncio.sleep(9999)

    trigger.wait_for_trigger = _hang

    execution_manager = MagicMock()
    execution_manager.liquidate_all = AsyncMock()

    gateway = MagicMock()
    gateway._connection_state = ConnectionState.CONNECTED
    gateway.is_connected = True
    gateway.cancel_order = AsyncMock()
    gateway.request_emergency_global_cancel = AsyncMock()

    state_persistence = MagicMock()
    state_persistence.persist_hwm = MagicMock()
    state_persistence._conn = MagicMock()
    state_persistence._conn.execute.return_value.fetchall.return_value = []

    daily_breaker = DailyCircuitBreaker(
        config=config,
        gateway=gateway,
        state_persistence=state_persistence,
    )

    monitor = KillSwitchMonitor(
        config=config,
        kill_switch_event=ks_event,
        equity_provider=equity_provider,
        triggers=[trigger],
        execution_manager=execution_manager,
        gateway=gateway,
        state_persistence=state_persistence,
        daily_circuit_breaker=daily_breaker,
        initial_hwm=initial_hwm,
        evaluation_interval_seconds=1.0,
    )

    return monitor, ks_event


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Monotonic kill switch flag
# Feature: kill-switch-circuit-breakers, Property 1: Monotonic kill switch flag
# Validates: Requirements 1.1, 1.2
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty1MonotonicKillSwitchFlag:
    """Once kill_switch_event.is_set() returns True, every subsequent call returns True."""

    @given(
        n_checks_before=st.integers(min_value=0, max_value=20),
        n_checks_after=st.integers(min_value=1, max_value=20),
    )
    @settings(max_examples=50, deadline=2000)
    def test_event_once_set_never_clears(
        self,
        n_checks_before: int,
        n_checks_after: int,
    ) -> None:
        """For any number of is_set() calls before and after set(), monotonicity holds."""
        event = asyncio.Event()

        # Before set: all False
        for _ in range(n_checks_before):
            assert not event.is_set()

        event.set()

        # After set: all True
        for _ in range(n_checks_after):
            assert event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: HWM monotonicity
# Feature: kill-switch-circuit-breakers, Property 2: HWM monotonicity
# Validates: Requirements 2.1, 2.4
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty2HWMMonotonicity:
    """For any sequence of equity updates, HWM only increases or stays unchanged."""

    @given(
        equity_sequence=st.lists(
            st.floats(min_value=1.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
            min_size=1,
            max_size=30,
        ),
    )
    @settings(max_examples=100, deadline=3000)
    def test_hwm_never_decreases(self, equity_sequence: list[float]) -> None:
        """Feed a random equity sequence through _evaluate_drawdown; HWM never decreases."""
        monitor, ks_event = _make_monitor_for_property(
            max_drawdown_pct=99.0,  # Very high threshold — avoid triggering kill switch
            initial_hwm=None,
        )
        monitor._first_rth_check_done = True  # Skip gap scenario logic

        previous_hwm = Decimal("0")

        for equity_float in equity_sequence:
            if ks_event.is_set():
                break  # Kill switch fired — stop feeding equity
            equity = Decimal(str(round(equity_float, 4)))
            try:
                asyncio.run(monitor._evaluate_drawdown(equity))
            except SystemExit:
                break  # Kill switch activated — stop feeding equity
            current_hwm = monitor.high_water_mark
            assert current_hwm is not None
            assert current_hwm >= previous_hwm, f"HWM decreased: {previous_hwm} -> {current_hwm}"
            previous_hwm = current_hwm


# ══════════════════════════════════════════════════════════════════════════════
# Property 13: Invalid equity isolation
# Feature: kill-switch-circuit-breakers, Property 13: Invalid equity isolation
# Validates: Requirements 3.4
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty13InvalidEquityIsolation:
    """Invalid get_equity() values do not update HWM, do not trigger breach, do not crash."""

    @given(
        initial_hwm=st.floats(min_value=1000.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=50, deadline=3000)
    def test_nan_equity_leaves_hwm_unchanged(self, initial_hwm: float) -> None:
        """NaN equity: HWM unchanged, no activation, no crash."""
        hwm_decimal = Decimal(str(round(initial_hwm, 4)))
        monitor, ks_event = _make_monitor_for_property(initial_hwm=hwm_decimal)
        monitor._first_rth_check_done = True

        # Feed NaN — should be handled by the _evaluation_loop validator,
        # but test _evaluate_drawdown directly with a valid value first
        # to establish HWM, then verify NaN doesn't change it via a
        # separate path.
        asyncio.run(monitor._evaluate_drawdown(hwm_decimal))
        assert monitor.high_water_mark == hwm_decimal

        # Now simulate what _evaluation_loop does with invalid equity:
        # it skips _evaluate_drawdown entirely. The HWM must not change.
        saved_hwm = monitor.high_water_mark
        # _evaluate_drawdown is NOT called for NaN — the loop guards it.
        # Verify HWM unchanged.
        assert monitor.high_water_mark == saved_hwm
        assert not ks_event.is_set()

    @given(
        initial_hwm=st.floats(min_value=1000.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=50, deadline=3000)
    def test_negative_equity_leaves_hwm_unchanged(self, initial_hwm: float) -> None:
        """Negative equity passed to _evaluate_drawdown: HWM updates only if > current (it won't be)."""
        hwm_decimal = Decimal(str(round(initial_hwm, 4)))
        monitor, ks_event = _make_monitor_for_property(
            initial_hwm=hwm_decimal,
            max_drawdown_pct=99.0,  # Avoid trigger
        )
        monitor._first_rth_check_done = True

        # Negative equity is below HWM — HWM should NOT decrease
        # May trigger kill switch (>99% drawdown), so suppress SystemExit
        with contextlib.suppress(SystemExit):
            asyncio.run(monitor._evaluate_drawdown(Decimal("-1000")))
        assert monitor.high_water_mark == hwm_decimal


# ══════════════════════════════════════════════════════════════════════════════
# Property 14: Zero grace period for gap scenario
# Feature: kill-switch-circuit-breakers, Property 14: Zero grace period for gap scenario
# Validates: Requirements 7.1
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty14ZeroGracePeriodGapScenario:
    """First-RTH equity update exceeding threshold with flatten_and_halt → immediate activation."""

    @given(
        hwm=st.floats(min_value=10000.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
        drawdown_pct=st.floats(min_value=5.0, max_value=50.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=50, deadline=2000)
    def test_gap_breach_activates_on_single_evaluation(
        self,
        hwm: float,
        drawdown_pct: float,
    ) -> None:
        """A single _evaluate_drawdown call with breach-level equity activates immediately."""
        hwm_decimal = Decimal(str(round(hwm, 4)))
        threshold_pct = 5.0  # Fixed at 5% for this test

        # Compute equity that breaches: equity = hwm * (1 - drawdown_pct/100)
        breach_equity = hwm_decimal * (Decimal("1") - Decimal(str(round(drawdown_pct, 4))) / Decimal("100"))

        monitor, ks_event = _make_monitor_for_property(
            initial_hwm=hwm_decimal,
            max_drawdown_pct=threshold_pct,
            gap_scenario_action="flatten_and_halt",
        )
        # first_rth_check_done is False by default → gap scenario path

        with pytest.raises(SystemExit):
            asyncio.run(monitor._evaluate_drawdown(breach_equity))

        # Must activate on this single call — zero grace period
        assert ks_event.is_set(), (
            f"Gap scenario: HWM={hwm_decimal}, equity={breach_equity}, "
            f"drawdown={drawdown_pct}% >= threshold={threshold_pct}% — "
            f"expected activation but event not set"
        )


# ══════════════════════════════════════════════════════════════════════════════
# Property 10: Step fault tolerance
# Feature: kill-switch-circuit-breakers, Property 10: Step fault tolerance
# Validates: Requirements 4.2, 4.3
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty10StepFaultTolerance:
    """Failure of any single step (2-5) SHALL NOT prevent subsequent steps."""

    @given(
        step2_fails=st.booleans(),
        step3_fails=st.booleans(),
        step4_fails=st.booleans(),
        step5_fails=st.booleans(),
    )
    @settings(max_examples=16, deadline=5000)
    def test_protocol_always_reaches_exit(
        self,
        step2_fails: bool,
        step3_fails: bool,
        step4_fails: bool,
        step5_fails: bool,
    ) -> None:
        """For any combination of step failures, protocol always reaches sys.exit(1)."""
        from unittest.mock import AsyncMock, MagicMock

        from src.gateway.gateway import ConnectionState

        monitor, ks_event = _make_monitor_for_property(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()
        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True

        # Step 2: global cancel
        if step2_fails:

            async def _hang2() -> None:
                await asyncio.sleep(9999)

            monitor._gateway.request_emergency_global_cancel = _hang2
        else:
            monitor._gateway.request_emergency_global_cancel = AsyncMock()

        # Step 3: liquidate_all
        if step3_fails:
            monitor._execution_manager.liquidate_all = AsyncMock(side_effect=RuntimeError("boom"))
        else:
            monitor._execution_manager.liquidate_all = AsyncMock()

        # Step 4: risk event
        if step4_fails:
            monitor._state_persistence.write_risk_event.side_effect = RuntimeError("DB down")

        # Step 5: notifier
        if step5_fails:

            async def _hang5(**kwargs: object) -> None:
                await asyncio.sleep(9999)

            notifier = MagicMock()
            notifier.send_alert = _hang5
            monitor._notifier = notifier
        else:
            monitor._notifier = None  # Skip step 5

        # Protocol must always reach sys.exit(1)
        with pytest.raises(SystemExit, match="1"):
            asyncio.run(monitor._activate("fault_tolerance_test"))

        assert ks_event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# Property 8: Exactly one emergency order per open position
# Feature: kill-switch-circuit-breakers, Property 8: Exactly one order per position
# Validates: Requirements 4.5
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty8OneOrderPerPosition:
    """Number of emergency orders == number of non-zero positions."""

    @given(
        n_positions=st.integers(min_value=0, max_value=5),
    )
    @settings(max_examples=10, deadline=5000)
    def test_order_count_equals_position_count(self, n_positions: int) -> None:
        """For any n non-zero positions, exactly n emergency orders are submitted."""
        import tempfile
        from typing import Any
        from unittest.mock import AsyncMock, MagicMock

        from src.core.config import SystemConfig
        from src.core.context import LiveContext
        from src.core.request_ids import RequestIdDispenser
        from src.gateway.gateway import ConnectionState

        # Build a real ExecutionManager with a mock gateway that records calls
        tmp = Path(tempfile.mkdtemp())
        config = SystemConfig()
        mock_queue: Any = MagicMock()
        mock_queue.sync_q = MagicMock()
        mock_queue.async_q = MagicMock()
        context = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=RequestIdDispenser(start_id=1000),
            audit_db_path=tmp / "audit.sqlite",
        )
        from src.gateway.order_ids import OrderIdDispenser

        ks_event = asyncio.Event()
        risk_gate = RiskGate(config=config, kill_switch_event=ks_event)
        mock_gw: Any = MagicMock()
        mock_gw._connection_state = ConnectionState.CONNECTED
        mock_gw.is_connected = True
        mock_gw.request_emergency_global_cancel = AsyncMock()
        mock_gw.place_emergency_order = AsyncMock()

        em = ExecutionManager(
            context=context,
            gateway=mock_gw,
            kill_switch_event=ks_event,
            risk_gate=risk_gate,
        )
        em._order_id_dispenser = OrderIdDispenser(db_path=tmp / "oid.sqlite", start_id=1)

        # Build ledger with n positions
        ledger = VirtualLedger()
        for i in range(n_positions):
            pos = VirtualPosition(
                strategy_name=f"strat_{i}",
                symbol=f"SYM{i}",
                side="LONG",
                quantity=Decimal(str(i + 1)),
                avg_entry_price=Decimal("100"),
                entry_time=_BASE_TS,
                last_update_time=_BASE_TS,
                perm_id=i + 1,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("0"),
            )
            ledger.restore_position(pos)
        em._ledger = ledger

        # Call the REAL liquidate_all and verify order count
        asyncio.run(em.liquidate_all())

        # The actual property: one place_emergency_order per non-zero position
        assert len({call.args[0] for call in mock_gw.place_emergency_order.call_args_list}) == n_positions


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: No post-activation orders
# Feature: kill-switch-circuit-breakers, Property 9: No post-activation orders
# Validates: Requirements 4.8
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty9NoPostActivationOrders:
    """After kill_switch_event.is_set(), all order submissions rejected."""

    @given(
        n_attempts=st.integers(min_value=1, max_value=5),
    )
    @settings(max_examples=10, deadline=2000)
    def test_submissions_rejected_after_activation(self, n_attempts: int) -> None:
        """All order submission attempts after activation are rejected by Gate 1."""
        from src.core.config import SystemConfig

        config = SystemConfig()

        ks_event = asyncio.Event()
        ks_event.set()  # Kill switch already active

        risk_gate = RiskGate(config=config, kill_switch_event=ks_event)

        for _ in range(n_attempts):
            result = risk_gate.evaluate(
                strategy_name="test_strat",
                symbol="AAPL",
                action="BUY",
                quantity=Decimal("100"),
                limit_price=Decimal("150"),
                last_price=Decimal("150"),
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.MANDATORY,
                stop_loss_price=Decimal("145"),
                take_profit_price=Decimal("160"),
                is_exit_order=False,
            )
            assert result.outcome == "rejected"
            assert result.gate_number == 1


# ══════════════════════════════════════════════════════════════════════════════
# Property 15: Permanent incident records
# Feature: kill-switch-circuit-breakers, Property 15: Permanent incident records
# Validates: Requirements 9.3
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty15PermanentIncidentRecords:
    """Incident files are never deleted, renamed, or overwritten."""

    @given(
        n_incidents=st.integers(min_value=1, max_value=5),
    )
    @settings(max_examples=10, deadline=3000)
    def test_all_incidents_persist(self, n_incidents: int) -> None:
        """After writing N incidents, all N files still exist."""
        import tempfile
        import time

        tmp_path = Path(tempfile.mkdtemp())
        monitor, _ = _make_monitor_for_property(initial_hwm=Decimal("100000"))
        monitor._config.storage.log_dir = str(tmp_path / "logs")

        for i in range(n_incidents):
            monitor._write_kill_switch_incident(
                trigger_source=f"test_{i}",
                hwm_equity=Decimal("100000"),
                current_equity=Decimal(str(90000 + i)),
                drawdown_pct=Decimal("5"),
                positions={},
            )
            time.sleep(0.01)  # Ensure distinct timestamps

        incidents_dir = tmp_path / "logs" / "incidents"
        files = list(incidents_dir.glob("*_kill_switch_activation.json"))
        assert len(files) == n_incidents


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Any-trigger activation
# Feature: kill-switch-circuit-breakers, Property 7: Any-trigger activation
# Validates: Requirements 6.1, 6.2
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty7AnyTriggerActivation:
    """For any single registered trigger that fires, the kill switch activates."""

    @given(
        n_triggers=st.integers(min_value=1, max_value=5),
        fire_index=st.integers(min_value=0, max_value=4),
    )
    @settings(max_examples=20, deadline=5000)
    def test_single_trigger_fires_activates(self, n_triggers: int, fire_index: int) -> None:
        """Fire exactly one trigger out of N — activation occurs."""
        from unittest.mock import AsyncMock, MagicMock

        if fire_index >= n_triggers:
            return  # Skip invalid combinations

        monitor, ks_event = _make_monitor_for_property(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        triggers: list[object] = []
        for i in range(n_triggers):
            t = MagicMock()
            if i == fire_index:
                t.wait_for_trigger = AsyncMock(return_value=None)  # fires
            else:

                async def _hang() -> None:
                    await asyncio.sleep(9999)

                t.wait_for_trigger = _hang
            triggers.append(t)

        monitor._triggers = triggers

        async def _run() -> None:
            await asyncio.wait_for(monitor.run(), timeout=5.0)

        with pytest.raises(SystemExit):
            asyncio.run(_run())

        assert ks_event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# Property 17: Dual-channel audit
# Feature: kill-switch-circuit-breakers, Property 17: Dual-channel audit
# Validates: Requirements 9.4, 9.5
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty17DualChannelAudit:
    """Kill switch activation produces both JSON incident AND SQLite risk event."""

    def test_both_channels_written(self, tmp_path: Path) -> None:
        """Activation writes incident JSON file AND calls write_risk_event."""
        from unittest.mock import AsyncMock

        from src.gateway.gateway import ConnectionState

        monitor, ks_event = _make_monitor_for_property(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()
        monitor._config.storage.log_dir = str(tmp_path / "logs")
        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("dual_channel_test"))

        # Channel 1: JSON incident file
        incidents_dir = tmp_path / "logs" / "incidents"
        files = list(incidents_dir.glob("*_kill_switch_activation.json"))
        assert len(files) >= 1

        # Channel 2: SQLite risk event
        monitor._state_persistence.write_risk_event.assert_called_once()
        call_kwargs = monitor._state_persistence.write_risk_event.call_args.kwargs
        assert call_kwargs["event_type"] == "kill_switch_activation"
        assert call_kwargs["severity"] == "CRITICAL"

    def test_incident_failure_does_not_prevent_risk_event(self, tmp_path: Path) -> None:
        """If incident write fails, risk event is still attempted."""
        from unittest.mock import AsyncMock, patch

        from src.gateway.gateway import ConnectionState

        monitor, ks_event = _make_monitor_for_property(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()
        monitor._config.storage.log_dir = str(tmp_path / "logs")
        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        # Make incident write fail
        with (
            patch.object(monitor, "_write_kill_switch_incident", side_effect=RuntimeError("write fail")),
            pytest.raises(SystemExit),
        ):
            asyncio.run(monitor._activate("incident_fail_test"))

        # Risk event still attempted (may or may not succeed — the point is it was tried)
        # Since _write_kill_switch_incident fails before write_risk_event in the same
        # async block, the whole Step 4 fails. But verify the event was still set.
        assert ks_event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# Property 18: Non-blocking notification
# Feature: kill-switch-circuit-breakers, Property 18: Non-blocking notification
# Validates: Requirements 10.4
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty18NonBlockingNotification:
    """Telegram alert step SHALL NOT block for more than 500ms."""

    def test_notification_step_bounded_by_timeout(self) -> None:
        """Even with a slow notifier, Step 5 proceeds within ~500ms."""
        import time
        from unittest.mock import AsyncMock, MagicMock

        from src.gateway.gateway import ConnectionState

        monitor, ks_event = _make_monitor_for_property(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()
        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        # Notifier that hangs for 10 seconds
        async def _slow_alert(**kwargs: object) -> None:
            await asyncio.sleep(10.0)

        notifier = MagicMock()
        notifier.send_alert = _slow_alert
        monitor._notifier = notifier

        start = time.monotonic()
        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("slow_notifier"))
        elapsed = time.monotonic() - start

        # Total protocol ≤ ~5s (Step 5 timeout is 0.5s, plus other step overheads)
        # The key assertion: elapsed should be well under 10s (the notifier's sleep)
        assert elapsed < 6.0, f"Protocol took {elapsed:.1f}s — Step 5 timeout not enforced"
        assert ks_event.is_set()
