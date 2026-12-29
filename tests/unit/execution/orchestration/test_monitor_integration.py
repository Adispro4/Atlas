# Feature: theoretical-performance-monitor
# Task 7.4: Integration tests for theoretical monitor hooks in dispatcher,
# scheduler, and execution manager.
"""Integration tests for theoretical monitor hooks.

Verifies that ``StrategyDispatcher``, ``UniverseRebalanceScheduler``, and
``ExecutionManager`` correctly call ``TheoreticalPerformanceMonitor``
methods at the design-specified integration points (Feature 8.4 Layer 4).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd


if TYPE_CHECKING:
    from pathlib import Path

    import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orchestration.dispatcher import (
    ComputationBudgetEnforcer,
    StrategyDispatcher,
    _ActiveStrategy,
)
from src.execution.orders.execution import ExecutionManager, VirtualLedger
from src.execution.orders.risk import RiskGate
from src.execution.universe.universe_scheduler import UniverseRebalanceScheduler
from src.gateway.order_ids import OrderIdDispenser


# ── Helpers ───────────────────────────────────────────────────────────────────


def _valid_signal_dict() -> dict[str, object]:
    """Minimal dict that passes ``SignalOutput`` validation."""
    return {
        "signal": 1,
        "confidence": 0.8,
        "target_position_size": 100.0,
        "metadata": {"stop_loss_price": 145.0, "take_profit_price": 160.0},
    }


def _make_df() -> pd.DataFrame:
    """Build a minimal DataFrame for dispatch tests."""
    return pd.DataFrame(
        {"close": [150.0, 151.0, 152.0]},
        index=pd.date_range("2026-01-05 14:00", periods=3, freq="5min", tz="UTC"),
    )


def _make_dispatcher(
    *,
    theoretical_monitor: Any | None = None,
    kill_switch: bool = False,
) -> tuple[StrategyDispatcher, MagicMock]:
    """Build a ``StrategyDispatcher`` with mocked dependencies.

    Returns ``(dispatcher, mock_execution_manager)``.
    """
    config = SystemConfig(
        risk={
            "per_strategy_max_notional_usd": 250000,
            "per_strategy_max_contracts": 10000,
            "max_position_size_usd": 500000,
        },
    )
    mock_context = MagicMock()
    mock_context.config = config

    mock_em = AsyncMock()
    mock_sp = MagicMock()
    mock_sp.get_state.return_value = "active"
    mock_gw = MagicMock()
    kill_event = asyncio.Event()
    if kill_switch:
        kill_event.set()

    dispatcher = StrategyDispatcher(
        context=mock_context,
        feed_manager=MagicMock(),
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=kill_event,
        theoretical_monitor=theoretical_monitor,
    )
    return dispatcher, mock_em


def _make_active(
    *,
    name: str = "test_sma",
    timeframe: str = "5 mins",
    signal_return: dict[str, object] | None = None,
) -> _ActiveStrategy:
    """Build an ``_ActiveStrategy`` with a mock strategy instance."""
    mock_strategy = MagicMock()
    mock_strategy.name = name
    mock_strategy.timeframe = timeframe
    mock_strategy.min_warmup_bars = 20
    mock_strategy.generate_signals.return_value = signal_return if signal_return is not None else _valid_signal_dict()

    return _ActiveStrategy(
        name=name,
        instance=mock_strategy,
        contract=MagicMock(),
        timeframe=timeframe,
        min_warmup_bars=20,
        dispatch_mode="tick",
        budget_enforcer=ComputationBudgetEnforcer(budget_ms=5000),
        bars_delivered=20,
    )


def _make_em_context(tmp_path: Path) -> LiveContext:
    """Build a minimal ``LiveContext`` for ``ExecutionManager`` tests."""
    config = SystemConfig(
        risk={
            "per_strategy_max_notional_usd": 250000,
            "per_strategy_max_contracts": 10000,
            "max_position_size_usd": 500000,
        },
    )
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=tmp_path / "audit.sqlite",
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
    )


_ORDER_AUDIT_DDL: str = """
CREATE TABLE IF NOT EXISTS order_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    perm_id INTEGER,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    order_type TEXT NOT NULL,
    quantity REAL NOT NULL,
    limit_price REAL,
    aux_price REAL,
    status TEXT NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    remaining_qty REAL NOT NULL,
    avg_fill_price REAL,
    last_fill_price REAL,
    parent_id INTEGER,
    timeframe TEXT NOT NULL,
    error_code INTEGER,
    rejection_reason TEXT,
    rebalance_id TEXT,
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    last_updated_at TEXT NOT NULL,
    UNIQUE(order_id)
)
"""


def _create_audit_db(db_path: Path) -> None:
    """Create a fresh audit DB with the ``order_audit`` DDL."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(_ORDER_AUDIT_DDL)
    conn.commit()
    conn.close()


def _insert_audit_order(
    db_path: Path,
    *,
    order_id: int,
    rebalance_id: str | None,
    strategy_name: str = "test_sma",
    symbol: str = "AAPL",
) -> None:
    """Insert a minimal ``order_audit`` row for testing."""
    conn = sqlite3.connect(str(db_path))
    now_iso = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, strategy_name, symbol, action, order_type, quantity, "
        "status, remaining_qty, timeframe, rebalance_id, created_at, last_updated_at) "
        "VALUES (?, ?, ?, 'BUY', 'LMT', 100, 'SUBMITTED', 100, '5 mins', ?, ?, ?)",
        (order_id, strategy_name, symbol, rebalance_id, now_iso, now_iso),
    )
    conn.commit()
    conn.close()


# ── Dispatcher integration ────────────────────────────────────────────────────


class TestDispatcherMonitorIntegration:
    """Verify dispatcher calls register_cycle and capture_orders on signal submission."""

    def test_register_and_capture_called_on_signal(self) -> None:
        """Non-flat signal → register_cycle + capture_orders called with correct args."""
        mock_monitor = MagicMock()
        dispatcher, mock_em = _make_dispatcher(theoretical_monitor=mock_monitor)
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        # register_cycle called once
        mock_monitor.register_cycle.assert_called_once()
        call_kwargs = mock_monitor.register_cycle.call_args.kwargs
        assert call_kwargs["strategy_name"] == "test_sma"
        assert call_kwargs["strategy_type"] == "single_symbol"
        rebalance_id = call_kwargs["rebalance_id"]
        assert len(rebalance_id) == 32
        assert all(c in "0123456789abcdef" for c in rebalance_id)

        # capture_orders_from_audit called with same rebalance_id
        mock_monitor.capture_orders_from_audit.assert_called_once_with(rebalance_id)

        # submit_signal called with matching rebalance_id
        mock_em.submit_signal.assert_awaited_once()
        submit_kwargs = mock_em.submit_signal.call_args.kwargs
        assert submit_kwargs["rebalance_id"] == rebalance_id

    def test_none_monitor_no_exception(self) -> None:
        """Dispatcher with ``theoretical_monitor=None`` dispatches without error."""
        dispatcher, mock_em = _make_dispatcher(theoretical_monitor=None)
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_awaited_once()

    def test_monitor_exception_logged_submission_proceeds(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Monitor raising on register_cycle → ERROR logged, submit_signal still called."""
        mock_monitor = MagicMock()
        mock_monitor.register_cycle.side_effect = RuntimeError("monitor boom")
        dispatcher, mock_em = _make_dispatcher(theoretical_monitor=mock_monitor)
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        assert any("register_cycle failed" in r.message for r in caplog.records)
        assert any(r.domain == "[STRATEGY.EXEC]" for r in caplog.records if hasattr(r, "domain"))
        mock_em.submit_signal.assert_awaited_once()

    def test_flat_signal_skips_monitor(self) -> None:
        """Flat signal (signal=0) → no monitor calls, no submit."""
        mock_monitor = MagicMock()
        dispatcher, mock_em = _make_dispatcher(theoretical_monitor=mock_monitor)
        flat_signal = {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
        }
        active = _make_active(signal_return=flat_signal)
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_monitor.register_cycle.assert_not_called()
        mock_monitor.capture_orders_from_audit.assert_not_called()
        mock_em.submit_signal.assert_not_awaited()

    def test_capture_exception_logged_does_not_block(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Monitor raising on capture_orders → ERROR logged, dispatch completes."""
        mock_monitor = MagicMock()
        mock_monitor.capture_orders_from_audit.side_effect = RuntimeError("capture boom")
        dispatcher, _ = _make_dispatcher(theoretical_monitor=mock_monitor)
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        assert any("capture_orders failed" in r.message for r in caplog.records)


# ── Scheduler integration ─────────────────────────────────────────────────────


def _make_scheduler_context(
    *,
    universe_strategies: list[str] | None = None,
) -> MagicMock:
    """Build a minimal mock context for ``UniverseRebalanceScheduler``."""
    cfg = MagicMock()
    cfg.execution.universe_strategies = universe_strategies or []
    cfg.execution.daily_wake_time_et = "15:30"
    cfg.execution.order_submission_deadline_et = "15:55"
    cfg.execution.weekly_rebalance_day = 0
    cfg.execution.universe_bracket_overrides = {}
    cfg.execution.snapshot_timeout_sec = 5.0
    cfg.execution.stale_inline_refresh_max = 0
    cfg.execution.min_fresh_data_pct = 90.0
    cfg.backtest.universe_computation_timeout_sec = 10
    cfg.capital.strategy_weights = {}

    ctx = MagicMock()
    ctx.config = cfg
    counter = {"val": 1000}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    ctx.request_id_dispenser.next = _next
    return ctx


class TestSchedulerMonitorIntegration:
    """Verify scheduler calls register_cycle before submit and capture after."""

    def test_register_before_submit_capture_after(self) -> None:
        """Non-empty deltas → register_cycle before submit, capture after."""
        mock_monitor = MagicMock()

        ctx = _make_scheduler_context()
        mock_em = MagicMock()
        mock_em.ledger = VirtualLedger()
        mock_sp = MagicMock()
        mock_sp.get_state.return_value = "active"

        scheduler = UniverseRebalanceScheduler(
            context=ctx,
            execution_manager=mock_em,
            state_persistence=mock_sp,
            capital_allocator=MagicMock(),
            parquet_store=MagicMock(),
            gateway=MagicMock(),
            kill_switch_event=asyncio.Event(),
            theoretical_monitor=mock_monitor,
        )

        # Build a mock _ActiveUniverseStrategy
        mock_strategy = MagicMock()
        mock_strategy.name = "test_universe"
        mock_strategy.universe_symbols = ["AAPL", "MSFT"]
        mock_strategy.rebalance_frequency = "daily"
        mock_strategy.consecutive_failures = 0

        # Mock portfolio target with model_dump_json
        mock_portfolio_target = MagicMock()
        mock_portfolio_target.model_dump_json.return_value = '{"positions": {"AAPL": 0.5}}'

        # Create a mock delta order
        mock_delta = MagicMock()

        # Capture call order
        call_order: list[str] = []
        mock_monitor.register_cycle.side_effect = lambda **kw: call_order.append("register")
        mock_monitor.capture_orders_from_audit.side_effect = lambda rid: call_order.append("capture")

        # Patch internal methods to control the cycle
        with (
            patch.object(scheduler, "_is_past_deadline", return_value=False),
            patch.object(scheduler, "_already_rebalanced_today", return_value=False),
            patch.object(scheduler, "_load_universe_data", new_callable=AsyncMock, return_value={"AAPL": MagicMock()}),
            patch.object(scheduler, "_generate_portfolio", new_callable=AsyncMock, return_value=mock_portfolio_target),
            patch.object(scheduler, "_submit_rebalance_orders", new_callable=AsyncMock) as mock_submit,
            patch(
                "src.execution.universe.universe_scheduler._DeltaComputationEngine.compute",
                return_value=[mock_delta],
            ),
            patch(
                "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
                new_callable=AsyncMock,
                return_value={"AAPL": 155.0, "MSFT": 310.0},
            ),
        ):
            asyncio.run(scheduler._run_rebalance_cycle(mock_strategy, asyncio.Event()))

        # register called before capture
        assert call_order == ["register", "capture"]

        # Verify register_cycle args
        reg_kwargs = mock_monitor.register_cycle.call_args.kwargs
        assert reg_kwargs["strategy_name"] == "test_universe"
        assert reg_kwargs["strategy_type"] == "universe"
        rebalance_id = reg_kwargs["rebalance_id"]
        assert len(rebalance_id) == 32

        # capture called with the same rebalance_id
        mock_monitor.capture_orders_from_audit.assert_called_once_with(rebalance_id)

        # submit_rebalance_orders was called
        mock_submit.assert_awaited_once()

    def test_zero_deltas_no_register(self) -> None:
        """Empty delta_orders → register_cycle NOT called."""
        mock_monitor = MagicMock()

        ctx = _make_scheduler_context()
        mock_em = MagicMock()
        mock_em.ledger = VirtualLedger()

        scheduler = UniverseRebalanceScheduler(
            context=ctx,
            execution_manager=mock_em,
            state_persistence=MagicMock(),
            capital_allocator=MagicMock(),
            parquet_store=MagicMock(),
            gateway=MagicMock(),
            kill_switch_event=asyncio.Event(),
            theoretical_monitor=mock_monitor,
        )

        mock_strategy = MagicMock()
        mock_strategy.name = "test_universe"
        mock_strategy.universe_symbols = ["AAPL"]
        mock_strategy.consecutive_failures = 0

        mock_portfolio_target = MagicMock()
        mock_portfolio_target.model_dump_json.return_value = '{"positions": {}}'

        with (
            patch.object(scheduler, "_is_past_deadline", return_value=False),
            patch.object(scheduler, "_already_rebalanced_today", return_value=False),
            patch.object(scheduler, "_load_universe_data", new_callable=AsyncMock, return_value={"AAPL": MagicMock()}),
            patch.object(scheduler, "_generate_portfolio", new_callable=AsyncMock, return_value=mock_portfolio_target),
            patch(
                "src.execution.universe.universe_scheduler._DeltaComputationEngine.compute",
                return_value=[],
            ),
            patch(
                "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
                new_callable=AsyncMock,
                return_value={"AAPL": 155.0},
            ),
        ):
            asyncio.run(scheduler._run_rebalance_cycle(mock_strategy, asyncio.Event()))

        mock_monitor.register_cycle.assert_not_called()
        mock_monitor.capture_orders_from_audit.assert_not_called()

    def test_none_monitor_no_exception(self) -> None:
        """Scheduler with ``theoretical_monitor=None`` runs without error."""
        ctx = _make_scheduler_context()
        mock_em = MagicMock()
        mock_em.ledger = VirtualLedger()

        scheduler = UniverseRebalanceScheduler(
            context=ctx,
            execution_manager=mock_em,
            state_persistence=MagicMock(),
            capital_allocator=MagicMock(),
            parquet_store=MagicMock(),
            gateway=MagicMock(),
            kill_switch_event=asyncio.Event(),
            theoretical_monitor=None,
        )

        mock_strategy = MagicMock()
        mock_strategy.name = "test_universe"
        mock_strategy.universe_symbols = ["AAPL"]
        mock_strategy.consecutive_failures = 0

        mock_portfolio_target = MagicMock()
        mock_portfolio_target.model_dump_json.return_value = '{"positions": {"AAPL": 0.5}}'

        mock_delta = MagicMock()

        with (
            patch.object(scheduler, "_is_past_deadline", return_value=False),
            patch.object(scheduler, "_already_rebalanced_today", return_value=False),
            patch.object(scheduler, "_load_universe_data", new_callable=AsyncMock, return_value={"AAPL": MagicMock()}),
            patch.object(scheduler, "_generate_portfolio", new_callable=AsyncMock, return_value=mock_portfolio_target),
            patch.object(scheduler, "_submit_rebalance_orders", new_callable=AsyncMock),
            patch(
                "src.execution.universe.universe_scheduler._DeltaComputationEngine.compute",
                return_value=[mock_delta],
            ),
            patch(
                "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
                new_callable=AsyncMock,
                return_value={"AAPL": 155.0},
            ),
        ):
            asyncio.run(scheduler._run_rebalance_cycle(mock_strategy, asyncio.Event()))

        # No exception raised — test passes implicitly


# ── ExecutionManager integration ──────────────────────────────────────────────


class TestExecutionManagerMonitorIntegration:
    """Verify ExecutionManager calls update_fills when rebalance_id exists."""

    def test_update_fills_called_when_rebalance_id_exists(self, tmp_path: Path) -> None:
        """order_audit row with rebalance_id → update_fills called."""
        mock_monitor = MagicMock()
        context = _make_em_context(tmp_path)
        ks = asyncio.Event()
        risk_gate = RiskGate(config=context.config, kill_switch_event=ks)

        # Create audit DB and insert an order row with rebalance_id
        audit_path = tmp_path / "audit.sqlite"
        _create_audit_db(audit_path)
        test_rebalance_id = uuid.uuid4().hex
        _insert_audit_order(audit_path, order_id=42, rebalance_id=test_rebalance_id)

        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=risk_gate,
            theoretical_monitor=mock_monitor,
        )

        event: dict[str, object] = {
            "order_id": 42,
            "status": "Submitted",
            "filled": 0.0,
            "remaining": 100.0,
            "avg_fill_price": 0.0,
            "last_fill_price": 0.0,
            "perm_id": 12345,
            "strategy_name": "test_sma",
            "symbol": "AAPL",
        }
        asyncio.run(em.on_order_status(event))

        mock_monitor.update_fills.assert_called_once_with(test_rebalance_id)

    def test_null_rebalance_id_not_called(self, tmp_path: Path) -> None:
        """order_audit row with NULL rebalance_id → update_fills NOT called."""
        mock_monitor = MagicMock()
        context = _make_em_context(tmp_path)
        ks = asyncio.Event()
        risk_gate = RiskGate(config=context.config, kill_switch_event=ks)

        audit_path = tmp_path / "audit.sqlite"
        _create_audit_db(audit_path)
        _insert_audit_order(audit_path, order_id=43, rebalance_id=None)

        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=risk_gate,
            theoretical_monitor=mock_monitor,
        )

        event: dict[str, object] = {
            "order_id": 43,
            "status": "Submitted",
            "filled": 0.0,
            "remaining": 100.0,
            "avg_fill_price": 0.0,
            "last_fill_price": 0.0,
            "perm_id": 12346,
            "strategy_name": "test_sma",
            "symbol": "AAPL",
        }
        asyncio.run(em.on_order_status(event))

        mock_monitor.update_fills.assert_not_called()

    def test_none_monitor_no_exception(self, tmp_path: Path) -> None:
        """ExecutionManager with ``theoretical_monitor=None`` processes events normally."""
        context = _make_em_context(tmp_path)
        ks = asyncio.Event()
        risk_gate = RiskGate(config=context.config, kill_switch_event=ks)

        audit_path = tmp_path / "audit.sqlite"
        _create_audit_db(audit_path)
        _insert_audit_order(audit_path, order_id=44, rebalance_id=uuid.uuid4().hex)

        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=risk_gate,
            theoretical_monitor=None,
        )

        event: dict[str, object] = {
            "order_id": 44,
            "status": "Submitted",
            "filled": 0.0,
            "remaining": 100.0,
            "avg_fill_price": 0.0,
            "last_fill_price": 0.0,
            "perm_id": 12347,
            "strategy_name": "test_sma",
            "symbol": "AAPL",
        }
        # No exception raised
        asyncio.run(em.on_order_status(event))

    def test_update_fills_exception_logged_continues(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """update_fills raising → WARNING logged, on_order_status completes."""
        mock_monitor = MagicMock()
        mock_monitor.update_fills.side_effect = RuntimeError("monitor crash")
        context = _make_em_context(tmp_path)
        ks = asyncio.Event()
        risk_gate = RiskGate(config=context.config, kill_switch_event=ks)

        audit_path = tmp_path / "audit.sqlite"
        _create_audit_db(audit_path)
        test_rebalance_id = uuid.uuid4().hex
        _insert_audit_order(audit_path, order_id=45, rebalance_id=test_rebalance_id)

        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=risk_gate,
            theoretical_monitor=mock_monitor,
        )

        event: dict[str, object] = {
            "order_id": 45,
            "status": "Submitted",
            "filled": 0.0,
            "remaining": 100.0,
            "avg_fill_price": 0.0,
            "last_fill_price": 0.0,
            "perm_id": 12348,
            "strategy_name": "test_sma",
            "symbol": "AAPL",
        }

        with caplog.at_level(logging.WARNING, logger="src.execution.orders.execution"):
            asyncio.run(em.on_order_status(event))

        assert any("update_fills failed" in r.message for r in caplog.records)

    def test_no_audit_db_path_skips_monitor(self, tmp_path: Path) -> None:
        """When audit_db_path is None, monitor hook is skipped entirely."""
        mock_monitor = MagicMock()
        config = SystemConfig(
            risk={
                "per_strategy_max_notional_usd": 250000,
                "per_strategy_max_contracts": 10000,
                "max_position_size_usd": 500000,
            },
        )
        mock_queue: Any = MagicMock()
        mock_queue.sync_q = MagicMock()
        mock_queue.async_q = MagicMock()
        mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
        context = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=RequestIdDispenser(start_id=1000),
            audit_db_path=None,
            order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
        )
        ks = asyncio.Event()
        risk_gate = RiskGate(config=context.config, kill_switch_event=ks)

        em = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=ks,
            risk_gate=risk_gate,
            theoretical_monitor=mock_monitor,
        )

        event: dict[str, object] = {
            "order_id": 46,
            "status": "Submitted",
            "filled": 0.0,
            "remaining": 100.0,
            "avg_fill_price": 0.0,
            "last_fill_price": 0.0,
            "perm_id": 12349,
            "strategy_name": "test_sma",
            "symbol": "AAPL",
        }
        asyncio.run(em.on_order_status(event))

        mock_monitor.update_fills.assert_not_called()
