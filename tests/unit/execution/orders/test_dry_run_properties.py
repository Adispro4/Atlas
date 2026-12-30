# Feature: dry-run-mode
# Property-based tests for Feature 9.1 correctness properties P1, P2, P12, P14.
"""Hypothesis property tests for dry run mode configuration and gateway blocking.

Property 1: Client ID pairwise uniqueness
Property 2: Active client ID routing
Property 12: Path contamination fail-fast
Property 14: Gateway order method blocking
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.core.config import IBKRConfig, SystemConfig
from src.core.context import LiveContext
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import _ORDER_MUTATING_METHODS, ConnectionState, IBKRGateway


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Client ID pairwise uniqueness
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_1_ClientIdPairwiseUniqueness:
    """# Feature: dry-run-mode, Property 1: Client ID pairwise uniqueness

    For any four non-negative integers (client_id_live, client_id_paper,
    client_id_dry_run, client_id_research), IBKRConfig validation succeeds if and
    only if all four values are pairwise distinct.

    Validates: Requirements 1.4, 2.6
    """

    @given(
        live=st.integers(min_value=0, max_value=100),
        paper=st.integers(min_value=0, max_value=100),
        dry_run=st.integers(min_value=0, max_value=100),
        research=st.integers(min_value=0, max_value=100),
    )
    @settings(max_examples=200)
    def test_validation_matches_pairwise_distinctness(self, live: int, paper: int, dry_run: int, research: int) -> None:
        ids = {
            "client_id_live": live,
            "client_id_paper": paper,
            "client_id_dry_run": dry_run,
            "client_id_research": research,
        }
        if len(set(ids.values())) == len(ids):
            config = IBKRConfig(**ids)
            assert config.client_id_live == live
            assert config.client_id_paper == paper
            assert config.client_id_dry_run == dry_run
            assert config.client_id_research == research
        else:
            with pytest.raises(ValidationError, match="must differ"):
                IBKRConfig(**ids)


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: Active client ID routing
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_2_ActiveClientIdRouting:
    """# Feature: dry-run-mode, Property 2: Active client ID routing

    For any valid IBKRConfig across all three trading modes, active_client_id
    returns client_id_dry_run when mode is 'dry_run', client_id_paper when
    'paper', client_id_live when 'live'.

    Validates: Requirements 1.5, 2.2
    """

    @given(
        live=st.integers(min_value=0, max_value=50),
        paper=st.integers(min_value=51, max_value=100),
        dry_run=st.integers(min_value=101, max_value=150),
    )
    @settings(max_examples=100)
    def test_routing_correct_for_all_modes(self, live: int, paper: int, dry_run: int) -> None:
        for mode, expected_field in [
            ("live", live),
            ("paper", paper),
            ("dry_run", dry_run),
        ]:
            config = IBKRConfig(
                trading_mode=mode,  # type: ignore[arg-type]
                client_id_live=live,
                client_id_paper=paper,
                client_id_dry_run=dry_run,
                client_id_research=200,
            )
            assert config.active_client_id == expected_field


# ══════════════════════════════════════════════════════════════════════════════
# Property 12: Path contamination fail-fast
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_12_PathContaminationFailFast:
    """# Feature: dry-run-mode, Property 12: Path contamination fail-fast

    For any SystemConfig with trading_mode == 'dry_run' where
    storage.live_state_db resolves to ./data/live_state.sqlite OR
    storage.audit_db resolves to ./data/audit.sqlite, a ConfigurationError
    is raised during validation.

    Validates: Requirements 2.4, 10.1
    """

    def test_default_state_db_contaminates(self) -> None:
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError):
            SystemConfig(
                ibkr={"trading_mode": "dry_run"},
                storage={"live_state_db": "./data/live_state.sqlite"},
            )

    def test_default_audit_db_contaminates(self) -> None:
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError):
            SystemConfig(
                ibkr={"trading_mode": "dry_run"},
                storage={
                    "live_state_db": "./data/dry_run_state.sqlite",
                    "audit_db": "./data/audit.sqlite",
                },
            )

    @given(
        suffix=st.text(
            alphabet=st.characters(whitelist_categories=("Ll",), whitelist_characters="_"),
            min_size=1,
            max_size=10,
        ),
    )
    @settings(max_examples=50)
    def test_distinct_paths_always_pass(self, suffix: str) -> None:
        """Any dry run path that does NOT resolve to the default is accepted."""
        config = SystemConfig(
            ibkr={"trading_mode": "dry_run"},
            storage={
                "live_state_db": f"./data/dr_{suffix}_state.sqlite",
                "audit_db": f"./data/dr_{suffix}_audit.sqlite",
            },
        )
        assert config.ibkr.trading_mode == "dry_run"


# ══════════════════════════════════════════════════════════════════════════════
# Property 14: Gateway order method blocking
# ══════════════════════════════════════════════════════════════════════════════


def _make_dry_run_gateway() -> tuple[IBKRGateway, MagicMock]:
    """Construct an IBKRGateway in dry_run mode with a mock janus queue."""
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "client_id_dry_run": 3,
            "heartbeat_timeout_sec": 10,
            "trading_mode": "dry_run",
        },
        storage={
            "live_state_db": "./data/dry_run_state.sqlite",
            "audit_db": "./data/dry_run_audit.sqlite",
        },
    )
    mock_queue = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    dispenser = RequestIdDispenser(start_id=1000)
    context = LiveContext(config=config, janus_queue=mock_queue, request_id_dispenser=dispenser)
    return IBKRGateway(context), mock_queue


_BLOCKED_METHODS_AND_ARGS: dict[str, tuple[Any, ...]] = {
    "place_order": (1, MagicMock(), MagicMock()),
    "cancel_order": (1,),
    "request_global_cancel": (),
    "place_emergency_order": (1, MagicMock(), MagicMock()),
    "request_emergency_global_cancel": (),
}


class TestProperty_14_GatewayOrderMethodBlocking:
    """# Feature: dry-run-mode, Property 14: Gateway order method blocking

    For any call to place_order(), cancel_order(), request_global_cancel(),
    place_emergency_order(), or request_emergency_global_cancel() while
    trading_mode == 'dry_run' and gateway is CONNECTED, the call raises
    IBKRConnectionError without transmitting to TWS, regardless of whether
    logging succeeds or fails.

    Validates: Requirements 7.5, 7.6
    """

    @pytest.mark.parametrize("method_name", sorted(_ORDER_MUTATING_METHODS))
    def test_all_order_mutating_methods_blocked(self, method_name: str) -> None:
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED

        method = getattr(gw, method_name)
        args = _BLOCKED_METHODS_AND_ARGS[method_name]

        with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
            asyncio.run(method(*args))

    @pytest.mark.parametrize("method_name", sorted(_ORDER_MUTATING_METHODS))
    def test_blocking_even_when_logging_suppressed(self, method_name: str) -> None:
        """Rejection guarantee: IBKRConnectionError raised even if logger raises."""
        gw, _ = _make_dry_run_gateway()
        gw._connection_state = ConnectionState.CONNECTED

        method = getattr(gw, method_name)
        args = _BLOCKED_METHODS_AND_ARGS[method_name]

        # Force logger to raise — the gateway must still produce IBKRConnectionError
        import logging

        original_warning = logging.Logger.warning
        logging.Logger.warning = property(lambda self: (_ for _ in ()).throw(RuntimeError("log broken")))  # type: ignore[assignment]
        try:
            with pytest.raises(IBKRConnectionError, match="blocked in dry_run mode"):
                asyncio.run(method(*args))
        finally:
            logging.Logger.warning = original_warning  # type: ignore[assignment]

    def test_frozenset_contains_exactly_five_methods(self) -> None:
        """Verify _ORDER_MUTATING_METHODS covers all five expected methods."""
        expected = {
            "cancel_order",
            "place_emergency_order",
            "place_order",
            "request_emergency_global_cancel",
            "request_global_cancel",
        }
        assert expected == _ORDER_MUTATING_METHODS


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: Monitoring-only non-activation
# ══════════════════════════════════════════════════════════════════════════════


def _make_dry_run_monitor(
    *,
    max_drawdown_pct: float = 5.0,
    daily_loss_limit: float = 10000.0,
    initial_hwm: Decimal | None = None,
    equity: Decimal | None = None,
) -> tuple[Any, asyncio.Event, Any, Any]:
    """Create a KillSwitchMonitor in dry_run mode with mock dependencies."""
    if initial_hwm is None:
        initial_hwm = Decimal("100000")
    if equity is None:
        equity = Decimal("100000")
    import tempfile
    from unittest.mock import AsyncMock, MagicMock

    from src.execution.orders.risk import DailyCircuitBreaker, KillSwitchMonitor

    config = MagicMock()
    config.risk.kill_switch_max_drawdown_pct = max_drawdown_pct
    config.risk.gap_scenario_action = "flatten_and_halt"
    config.risk.daily_loss_limit_usd = daily_loss_limit
    config.ibkr.trading_mode = "dry_run"
    config.storage.log_dir = tempfile.mkdtemp()

    ks_event = asyncio.Event()
    equity_provider = MagicMock()
    equity_provider.get_equity = AsyncMock(return_value=equity)

    trigger = MagicMock()

    async def _hang() -> None:
        await asyncio.sleep(9999)

    trigger.wait_for_trigger = _hang

    execution_manager = MagicMock()
    execution_manager.liquidate_all = AsyncMock()

    gateway = MagicMock()
    gateway.is_connected = True
    gateway.request_emergency_global_cancel = AsyncMock()
    gateway.cancel_order = AsyncMock()

    state_persistence = MagicMock()
    state_persistence.persist_hwm = MagicMock()
    state_persistence.write_risk_event = MagicMock()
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
    )
    return monitor, ks_event, state_persistence, daily_breaker


class TestProperty_9_MonitoringOnlyNonActivation:
    """# Feature: dry-run-mode, Property 9: Monitoring-only non-activation

    For any equity sequence that breaches the global drawdown threshold or
    daily loss limit while trading_mode == 'dry_run', kill_switch_event.is_set()
    remains False AND daily_circuit_breaker.is_halted remains False.

    Validates: Requirements 5.3, 5.4, 5.5
    """

    @given(
        drop_pct=st.integers(min_value=6, max_value=50),
    )
    @settings(max_examples=30)
    def test_global_drawdown_never_activates(self, drop_pct: int) -> None:
        monitor, ks_event, _, _ = _make_dry_run_monitor(max_drawdown_pct=5.0)
        # Pass gap scenario first
        asyncio.run(monitor._evaluate_drawdown(Decimal("100000")))
        equity = Decimal("100000") * (Decimal("100") - Decimal(str(drop_pct))) / Decimal("100")
        asyncio.run(monitor._evaluate_drawdown(equity))
        assert not ks_event.is_set()

    @given(
        loss_usd=st.integers(min_value=10001, max_value=50000),
    )
    @settings(max_examples=30)
    def test_daily_loss_never_halts(self, loss_usd: int) -> None:
        _, _, _, daily_breaker = _make_dry_run_monitor(daily_loss_limit=10000.0)
        daily_breaker.evaluate(Decimal("100000"))  # Capture session start
        equity = Decimal("100000") - Decimal(str(loss_usd))
        daily_breaker.evaluate(equity)
        assert not daily_breaker.is_halted


# ══════════════════════════════════════════════════════════════════════════════
# Property 10: Would-trigger risk event persistence
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_10_WouldTriggerPersistence:
    """# Feature: dry-run-mode, Property 10: Would-trigger risk event persistence

    For any threshold breach (global drawdown, daily loss, or gap scenario)
    in dry run mode, exactly one risk_events row is written with
    event_type = 'dry_run_would_trigger' containing a trigger_source.

    Validates: Requirements 5.7
    """

    def test_global_drawdown_risk_event_content(self) -> None:
        monitor, _, sp, _ = _make_dry_run_monitor(max_drawdown_pct=5.0)
        # Pass gap scenario first
        asyncio.run(monitor._evaluate_drawdown(Decimal("100000")))
        sp.write_risk_event.reset_mock()
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))

        sp.write_risk_event.assert_called_once()
        kw = sp.write_risk_event.call_args[1]
        assert kw["event_type"] == "dry_run_would_trigger"
        assert "trigger_source=global_drawdown" in kw["reason"]
        assert "hwm=" in kw["reason"]
        assert "equity=" in kw["reason"]
        assert "drawdown_pct=" in kw["reason"]
        assert "threshold_pct=" in kw["reason"]

    def test_gap_scenario_risk_event_content(self) -> None:
        monitor, _, sp, _ = _make_dry_run_monitor(max_drawdown_pct=5.0)
        # First evaluation is the gap scenario check
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))

        sp.write_risk_event.assert_called_once()
        kw = sp.write_risk_event.call_args[1]
        assert kw["event_type"] == "dry_run_would_trigger"
        assert "trigger_source=gap_scenario" in kw["reason"]
        assert "action=" in kw["reason"]

    def test_daily_loss_risk_event_content(self) -> None:
        _, _, sp, daily_breaker = _make_dry_run_monitor(daily_loss_limit=10000.0)
        daily_breaker.evaluate(Decimal("100000"))  # Session start
        daily_breaker.evaluate(Decimal("89000"))  # Breach

        sp.write_risk_event.assert_called_once()
        kw = sp.write_risk_event.call_args[1]
        assert kw["event_type"] == "dry_run_would_trigger"
        assert "trigger_source=daily_loss" in kw["reason"]
        assert "session_start=" in kw["reason"]
        assert "limit=" in kw["reason"]


# ══════════════════════════════════════════════════════════════════════════════
# Property 11: Once-per-transition warning emission
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_11_OncePerTransitionWarning:
    """# Feature: dry-run-mode, Property 11: Once-per-transition warning emission

    For any equity sequence where the global drawdown breaches the threshold,
    recovers below it, and re-breaches, exactly two WARNING messages are
    emitted (one per crossing transition). While drawdown remains above
    threshold, no additional warnings.

    Validates: Requirements 5.8
    """

    def test_two_crossings_produce_two_warnings(self) -> None:
        monitor, _, sp, _ = _make_dry_run_monitor(max_drawdown_pct=5.0)

        # Pass gap scenario first (safe equity)
        asyncio.run(monitor._evaluate_drawdown(Decimal("100000")))
        sp.write_risk_event.reset_mock()

        # First breach (Step 5)
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        assert sp.write_risk_event.call_count == 1

        # Stay above threshold — no additional warnings
        asyncio.run(monitor._evaluate_drawdown(Decimal("93000")))
        asyncio.run(monitor._evaluate_drawdown(Decimal("92000")))
        assert sp.write_risk_event.call_count == 1  # Still 1

        # Recovery below threshold
        asyncio.run(monitor._evaluate_drawdown(Decimal("98000")))

        # Second breach
        asyncio.run(monitor._evaluate_drawdown(Decimal("93500")))
        assert sp.write_risk_event.call_count == 2  # Now 2

    @given(
        n_above=st.integers(min_value=1, max_value=10),
    )
    @settings(max_examples=20)
    def test_n_above_threshold_evals_produce_one_warning(self, n_above: int) -> None:
        """N consecutive above-threshold evaluations produce exactly 1 risk_event."""
        monitor, _, sp, _ = _make_dry_run_monitor(max_drawdown_pct=5.0)

        # Pass gap scenario first
        asyncio.run(monitor._evaluate_drawdown(Decimal("100000")))
        sp.write_risk_event.reset_mock()

        for i in range(n_above):
            # Each equity is further below: 94000, 93000, 92000, ...
            equity = Decimal("94000") - Decimal(str(i * 1000))
            asyncio.run(monitor._evaluate_drawdown(equity))

        assert sp.write_risk_event.call_count == 1


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Simulated fill price computation
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_5_SimulatedFillPriceComputation:
    """# Feature: dry-run-mode, Property 5: Simulated fill price computation

    For any positive base_price, valid slippage_bps (0-500), and action
    in {BUY, SELL}, the computed fill price equals the exact Decimal
    formula and is always a Decimal.

    Validates: Requirements 3.1, 3.2
    """

    @given(
        base_price=st.decimals(
            min_value="0.01",
            max_value="100000",
            allow_nan=False,
            allow_infinity=False,
            places=2,
        ),
        slippage_bps=st.integers(min_value=0, max_value=500),
        action=st.sampled_from(["BUY", "SELL"]),
    )
    @settings(max_examples=200)
    def test_formula_correctness_and_decimal_type(
        self,
        base_price: Decimal,
        slippage_bps: int,
        action: str,
    ) -> None:
        from hypothesis import assume

        from src.execution.orders.execution import ExecutionManager

        slippage_factor = Decimal(str(slippage_bps)) / Decimal("10000")
        if action == "BUY":
            expected = base_price * (Decimal("1") + slippage_factor)
        else:
            expected = base_price * (Decimal("1") - slippage_factor)

        assume(expected > Decimal("0"))

        result = ExecutionManager._compute_simulated_fill_price(base_price, action, slippage_bps)
        assert result == expected
        assert isinstance(result, Decimal)


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Simulated fill round-trip ledger delta
# ══════════════════════════════════════════════════════════════════════════════


def _make_property_em(tmp_path: Any, *, action: str, qty: int) -> tuple[Any, Any]:
    """Build a dry-run ExecutionManager with audit DB for property tests."""
    import sqlite3

    from src.core.config import SystemConfig
    from src.core.context import LiveContext
    from src.core.request_ids import RequestIdDispenser
    from src.execution.orders.execution import ExecutionManager, VirtualLedger
    from src.execution.orders.risk import RiskGate
    from src.gateway.order_ids import OrderIdDispenser

    config = SystemConfig(
        ibkr={"trading_mode": "dry_run"},
        storage={
            "live_state_db": str(tmp_path / "dry_state.sqlite"),
            "audit_db": str(tmp_path / "dry_audit.sqlite"),
        },
        risk={
            "per_strategy_max_notional_usd": 250000,
            "per_strategy_max_contracts": 10000,
            "max_position_size_usd": 500000,
            "concentration_limit_pct": 100.0,
        },
    )
    mock_queue = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    ledger = VirtualLedger()

    # If SELL, pre-populate a LONG position so the ledger has something to sell
    if action == "SELL":
        from datetime import UTC, datetime

        ledger.on_fill(
            strategy_name="prop_strat",
            symbol="TEST",
            fill_qty=Decimal(str(qty * 2)),
            fill_price=Decimal("150"),
            perm_id=9999,
            timestamp=datetime.now(UTC),
        )

    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=tmp_path / "dry_audit.sqlite",
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=context.config, kill_switch_event=ks)
    em = ExecutionManager(
        context=context,
        gateway=MagicMock(),
        kill_switch_event=ks,
        risk_gate=risk_gate,
        ledger=ledger,
    )
    em.initialize_audit_db()

    # Pre-insert audit row
    conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
    from datetime import UTC, datetime

    now_iso = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, strategy_name, symbol, action, order_type, quantity, "
        "status, remaining_qty, timeframe, created_at, last_updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (100, "prop_strat", "TEST", action, "LMT", qty, "PENDING_SUBMIT", qty, "5 mins", now_iso, now_iso),
    )
    conn.commit()
    conn.close()

    return em, ledger


class TestProperty_6_SimulatedFillRoundTrip:
    """# Feature: dry-run-mode, Property 6: Simulated fill round-trip ledger delta

    For any signal that passes risk gates in dry run, the ledger delta
    equals the expected signed quantity.

    Validates: Requirements 3.5, 3.6
    """

    @given(
        qty=st.integers(min_value=1, max_value=1000),
        action=st.sampled_from(["BUY", "SELL"]),
    )
    @settings(max_examples=50)
    def test_ledger_delta_matches_expected(self, qty: int, action: str) -> None:
        import tempfile
        from pathlib import Path

        from ibapi.order import Order

        from src.execution.orders.risk import GateResult

        tmp_path = Path(tempfile.mkdtemp())
        em, ledger = _make_property_em(tmp_path, action=action, qty=qty)
        pos_before = ledger.get_position("prop_strat", "TEST").quantity

        parent_order = Order()
        parent_order.action = action
        parent_order.totalQuantity = float(qty)
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 150.0

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal(str(qty)))

        asyncio.run(
            em._simulate_dry_run_fill(
                orders=[(100, MagicMock(), parent_order)],
                parent_id=100,
                strategy_name="prop_strat",
                symbol="TEST",
                action=action,
                final_qty=Decimal(str(qty)),
                limit_price=Decimal("150"),
                last_price=Decimal("150"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        pos_after = ledger.get_position("prop_strat", "TEST").quantity
        expected_delta = Decimal(str(qty)) if action == "BUY" else -Decimal(str(qty))
        assert pos_after - pos_before == expected_delta


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Dry run audit lifecycle
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_7_DryRunAuditLifecycle:
    """# Feature: dry-run-mode, Property 7: Dry run audit lifecycle

    For any signal passing gates in dry run mode, the parent audit row
    transitions to DRY_RUN_FILLED and all children to DRY_RUN_CANCELLED.

    Validates: Requirements 3.3, 3.4
    """

    @given(
        n_children=st.integers(min_value=0, max_value=4),
    )
    @settings(max_examples=30)
    def test_parent_filled_children_cancelled(self, n_children: int) -> None:
        import sqlite3
        import tempfile
        from pathlib import Path

        from ibapi.order import Order

        from src.core.config import SystemConfig
        from src.core.context import LiveContext
        from src.core.request_ids import RequestIdDispenser
        from src.execution.orders.execution import ExecutionManager, VirtualLedger
        from src.execution.orders.risk import GateResult, RiskGate
        from src.gateway.order_ids import OrderIdDispenser

        tmp_path = Path(tempfile.mkdtemp())

        config = SystemConfig(
            ibkr={"trading_mode": "dry_run"},
            storage={
                "live_state_db": str(tmp_path / "dry_state.sqlite"),
                "audit_db": str(tmp_path / "dry_audit.sqlite"),
            },
        )
        mock_queue = MagicMock()
        mock_queue.sync_q = MagicMock()
        mock_queue.async_q = MagicMock()
        mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
        context = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=RequestIdDispenser(start_id=1000),
            audit_db_path=tmp_path / "dry_audit.sqlite",
            order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
        )
        ks = asyncio.Event()
        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=RiskGate(config=context.config, kill_switch_event=ks),
            ledger=VirtualLedger(),
        )
        em.initialize_audit_db()

        parent_id = 1000
        child_ids = [1001 + i for i in range(n_children)]
        all_ids = [parent_id, *child_ids]

        # Insert audit rows
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        from datetime import UTC, datetime

        now_iso = datetime.now(UTC).isoformat()
        for oid in all_ids:
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, strategy_name, symbol, action, order_type, quantity, "
                "status, remaining_qty, timeframe, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (oid, "prop_strat", "SYM", "BUY", "LMT", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
            )
        conn.commit()
        conn.close()

        # Build orders
        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 150.0

        orders: list[tuple[int, Any, Any]] = [(parent_id, MagicMock(), parent_order)]
        for cid in child_ids:
            child_order = Order()
            child_order.action = "SELL"
            child_order.totalQuantity = 10.0
            child_order.orderType = "LMT"
            child_order.lmtPrice = 160.0
            orders.append((cid, MagicMock(), child_order))

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))

        asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="prop_strat",
                symbol="SYM",
                action="BUY",
                final_qty=Decimal("10"),
                limit_price=Decimal("150"),
                last_price=Decimal("151"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        # Verify statuses
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        parent_status = conn.execute("SELECT status FROM order_audit WHERE order_id = ?", (parent_id,)).fetchone()[0]
        assert parent_status == "DRY_RUN_FILLED"

        for cid in child_ids:
            child_status = conn.execute("SELECT status FROM order_audit WHERE order_id = ?", (cid,)).fetchone()[0]
            assert child_status == "DRY_RUN_CANCELLED"
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# Property 8: Synthetic perm_id monotonicity
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_8_SyntheticPermIdMonotonicity:
    """# Feature: dry-run-mode, Property 8: Synthetic perm_id monotonicity

    For N simulated fills (1 ≤ N ≤ 50), the synthetic perm_ids are
    exactly -1, -2, ..., -N.

    Validates: Requirements 3.7
    """

    @given(
        n_fills=st.integers(min_value=1, max_value=20),
    )
    @settings(max_examples=30)
    def test_perm_ids_are_minus_1_through_minus_n(self, n_fills: int) -> None:
        import sqlite3
        import tempfile
        from pathlib import Path

        from ibapi.order import Order

        from src.core.config import SystemConfig
        from src.core.context import LiveContext
        from src.core.request_ids import RequestIdDispenser
        from src.execution.orders.execution import ExecutionManager, VirtualLedger
        from src.execution.orders.risk import GateResult, RiskGate
        from src.gateway.order_ids import OrderIdDispenser

        tmp_path = Path(tempfile.mkdtemp())

        config = SystemConfig(
            ibkr={"trading_mode": "dry_run"},
            storage={
                "live_state_db": str(tmp_path / "dry_state.sqlite"),
                "audit_db": str(tmp_path / "dry_audit.sqlite"),
            },
        )
        mock_queue = MagicMock()
        mock_queue.sync_q = MagicMock()
        mock_queue.async_q = MagicMock()
        mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
        context = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=RequestIdDispenser(start_id=1000),
            audit_db_path=tmp_path / "dry_audit.sqlite",
            order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
        )
        ks = asyncio.Event()
        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=RiskGate(config=context.config, kill_switch_event=ks),
            ledger=VirtualLedger(),
        )
        em.initialize_audit_db()

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))

        async def _run() -> list[int]:
            perm_ids: list[int] = []
            for i in range(n_fills):
                parent_order = Order()
                parent_order.action = "BUY"
                parent_order.totalQuantity = 10.0
                parent_order.orderType = "LMT"
                parent_order.lmtPrice = 150.0

                parent_id = 2000 + i
                conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
                from datetime import UTC, datetime

                now_iso = datetime.now(UTC).isoformat()
                conn.execute(
                    "INSERT INTO order_audit "
                    "(order_id, strategy_name, symbol, action, order_type, quantity, "
                    "status, remaining_qty, timeframe, created_at, last_updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        parent_id,
                        "prop_strat",
                        f"S{i}",
                        "BUY",
                        "LMT",
                        10.0,
                        "PENDING_SUBMIT",
                        10.0,
                        "5 mins",
                        now_iso,
                        now_iso,
                    ),
                )
                conn.commit()
                conn.close()

                await em._simulate_dry_run_fill(
                    orders=[(parent_id, MagicMock(), parent_order)],
                    parent_id=parent_id,
                    strategy_name="prop_strat",
                    symbol=f"S{i}",
                    action="BUY",
                    final_qty=Decimal("10"),
                    limit_price=Decimal("150"),
                    last_price=Decimal("151"),
                    gate_result=gate,
                    timeframe="5 mins",
                    sec_type="STK",
                )

                conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
                row = conn.execute("SELECT perm_id FROM order_audit WHERE order_id = ?", (parent_id,)).fetchone()
                conn.close()
                perm_ids.append(row[0])
            return perm_ids

        perm_ids = asyncio.run(_run())
        expected = [-(i + 1) for i in range(n_fills)]
        assert perm_ids == expected


# ══════════════════════════════════════════════════════════════════════════════
# Property 13: Non-positive fill price rejection
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_13_NonPositiveFillPriceRejection:
    """# Feature: dry-run-mode, Property 13: Non-positive fill price rejection

    For any (base_price, slippage_bps, action='SELL') where
    base_price * (1 - slippage_bps/10000) <= 0, _compute_simulated_fill_price
    raises ValueError and _simulate_dry_run_fill returns REJECTED with
    no ledger update.

    Validates: Requirements 3.8
    """

    @given(
        slippage_bps=st.integers(min_value=10000, max_value=20000),
        base_cents=st.integers(min_value=1, max_value=100),
    )
    @settings(max_examples=50)
    def test_compute_raises_value_error(self, slippage_bps: int, base_cents: int) -> None:
        from src.execution.orders.execution import ExecutionManager

        base_price = Decimal(str(base_cents)) / Decimal("100")
        # With slippage >= 10000 bps (100%) on SELL, result is always <= 0
        with pytest.raises(ValueError, match="non-positive"):
            ExecutionManager._compute_simulated_fill_price(base_price, "SELL", slippage_bps)

    @given(
        slippage_bps=st.integers(min_value=10000, max_value=15000),
    )
    @settings(max_examples=20)
    def test_simulate_returns_rejected_no_ledger_change(self, slippage_bps: int) -> None:
        import sqlite3
        import tempfile
        from pathlib import Path

        from ibapi.order import Order

        from src.core.config import SystemConfig
        from src.core.context import LiveContext
        from src.core.request_ids import RequestIdDispenser
        from src.execution.orders.execution import ExecutionManager, VirtualLedger
        from src.execution.orders.risk import GateResult, RiskGate
        from src.gateway.order_ids import OrderIdDispenser

        tmp_path = Path(tempfile.mkdtemp())

        config = SystemConfig(
            ibkr={"trading_mode": "dry_run"},
            storage={
                "live_state_db": str(tmp_path / "dry_state.sqlite"),
                "audit_db": str(tmp_path / "dry_audit.sqlite"),
            },
        )
        mock_queue = MagicMock()
        mock_queue.sync_q = MagicMock()
        mock_queue.async_q = MagicMock()
        mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
        context = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=RequestIdDispenser(start_id=1000),
            audit_db_path=tmp_path / "dry_audit.sqlite",
            order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
        )
        ks = asyncio.Event()
        ledger = VirtualLedger()
        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=RiskGate(config=context.config, kill_switch_event=ks),
            ledger=ledger,
        )
        em.initialize_audit_db()
        em._dry_run_slippage_bps = slippage_bps

        parent_id = 5000
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        from datetime import UTC, datetime

        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "prop_strat", "PENNY", "SELL", "LMT", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        parent_order = Order()
        parent_order.action = "SELL"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 0.5

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))

        result = asyncio.run(
            em._simulate_dry_run_fill(
                orders=[(parent_id, MagicMock(), parent_order)],
                parent_id=parent_id,
                strategy_name="prop_strat",
                symbol="PENNY",
                action="SELL",
                final_qty=Decimal("10"),
                limit_price=Decimal("0.5"),
                last_price=Decimal("0.5"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        assert result.status == "rejected"
        assert result.rejection_reason == "simulated_fill_price_invalid"
        # Ledger unchanged
        pos = ledger.get_position("prop_strat", "PENNY")
        assert pos.quantity == Decimal("0")


# ══════════════════════════════════════════════════════════════════════════════
# Zero-slippage explicit named test
# ══════════════════════════════════════════════════════════════════════════════


class TestZeroSlippageReturnsBasePrice:
    """Explicit named test: slippage_bps=0 returns base_price unchanged.

    When slippage is zero, the fill price must equal the base price exactly
    for both BUY and SELL actions (no adverse adjustment applied).
    """

    def test_zero_slippage_buy(self) -> None:
        """BUY with zero slippage returns base_price unchanged."""
        from src.execution.orders.execution import ExecutionManager

        result = ExecutionManager._compute_simulated_fill_price(Decimal("150.00"), "BUY", 0)
        assert result == Decimal("150.00")
        assert isinstance(result, Decimal)

    def test_zero_slippage_sell(self) -> None:
        """SELL with zero slippage returns base_price unchanged."""
        from src.execution.orders.execution import ExecutionManager

        result = ExecutionManager._compute_simulated_fill_price(Decimal("150.00"), "SELL", 0)
        assert result == Decimal("150.00")
        assert isinstance(result, Decimal)
