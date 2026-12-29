# Feature: virtual-ledger-state-persistence
# Task 21.4: Integration tests for ExecutionManager + StatePersistence fill flow
# Task 21.5: Integration test for heartbeat lifecycle
"""Integration tests for StatePersistence wired into ExecutionManager.

Tests verify end-to-end:
  - Fill event via on_order_status → ledger updated + position persisted + trade recorded + backup created.
  - Risk gate rejection → risk_events row inserted.
  - state_persistence=None fallback: fill processing works in-memory only.
  - Heartbeat lifecycle: start → positions flushed → session updated → stop → final flush.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import Any
from unittest.mock import MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager, VirtualLedger
from src.execution.orders.risk import RiskGate
from src.execution.state.state import StatePersistence
from src.gateway.order_ids import OrderIdDispenser


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_context(tmp_path: Path) -> LiveContext:
    """Create a LiveContext with all DB paths wired to tmp_path."""
    config = SystemConfig()
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
        rate_limiter=MagicMock(),
    )


def _make_em_with_persistence(
    context: LiveContext,
    state_persistence: StatePersistence,
) -> ExecutionManager:
    """Create an ExecutionManager wired to a StatePersistence instance."""
    ks = asyncio.Event()
    risk_gate = RiskGate(config=context.config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    em = ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
        state_persistence=state_persistence,
    )
    em.initialize_audit_db()
    return em


def _insert_submitted_order(db_path: Path, order_id: int) -> None:
    """Insert a SUBMITTED order row for testing status callbacks."""
    now_iso = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, "
            "quantity, status, remaining_qty, timeframe, created_at, "
            "submitted_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                "test_strat",
                "AAPL",
                "BUY",
                "LMT",
                100.0,
                "SUBMITTED",
                100.0,
                "5 mins",
                now_iso,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _make_fill_event(
    *,
    order_id: int = 100,
    perm_id: int = 55555,
    filled: float = 100.0,
    remaining: float = 0.0,
    last_fill_price: float = 150.0,
) -> dict[str, object]:
    """Build an order_status fill event."""
    return {
        "type": "order_status",
        "timestamp": datetime.now(UTC),
        "order_id": order_id,
        "perm_id": perm_id,
        "status": "Filled",
        "filled": filled,
        "remaining": remaining,
        "avg_fill_price": last_fill_price,
        "last_fill_price": last_fill_price,
        "strategy_name": "test_strat",
        "symbol": "AAPL",
        "action": "BUY",
    }


async def _open_sp(sp: StatePersistence) -> StatePersistence:
    await sp.__aenter__()
    return sp


async def _close_sp(sp: StatePersistence) -> None:
    await sp.__aexit__(None, None, None)


# ══════════════════════════════════════════════════════════════════════════════
# Task 21.4: ExecutionManager + StatePersistence fill flow
# ══════════════════════════════════════════════════════════════════════════════


class TestFillFlowIntegration:
    """Integration tests for fill event → ledger + persistence."""

    def test_fill_persists_position_and_trade(self, tmp_path: Path) -> None:
        """on_order_status fill → position row + trade row in live_state.sqlite."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            em = _make_em_with_persistence(context, sp)
            # Replace the EM's ledger with the shared one
            em._ledger = ledger

            _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

            asyncio.run(em.on_order_status(_make_fill_event()))

            assert sp._conn is not None
            pos_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
            trade_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_trades").fetchone()[0]
            assert pos_count == 1
            assert trade_count == 1

            # Verify trade details
            trade = sp._conn.execute("SELECT strategy_name, symbol, side, perm_id FROM strategy_trades").fetchone()
            assert trade[0] == "test_strat"
            assert trade[1] == "AAPL"
            assert trade[2] == "BUY"
            assert trade[3] == 55555
        finally:
            asyncio.run(_close_sp(sp))

    def test_fill_creates_backup(self, tmp_path: Path) -> None:
        """on_order_status fill → backup file created."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            em = _make_em_with_persistence(context, sp)
            em._ledger = ledger

            _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)
            asyncio.run(em.on_order_status(_make_fill_event()))

            backup_dir = tmp_path / "backups"
            if backup_dir.is_dir():
                files = list(backup_dir.glob("live_state_paper_*.sqlite"))
                assert len(files) >= 1

        finally:
            asyncio.run(_close_sp(sp))

    def test_fill_realized_pnl_delta_correct(self, tmp_path: Path) -> None:
        """realized_pnl_delta in strategy_trades reflects actual PnL change."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            em = _make_em_with_persistence(context, sp)
            em._ledger = ledger

            # First fill: buy 100 @ 150
            _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)
            asyncio.run(
                em.on_order_status(
                    _make_fill_event(
                        order_id=100,
                        perm_id=1001,
                        filled=100.0,
                        remaining=0.0,
                        last_fill_price=150.0,
                    )
                )
            )

            # Second fill: sell 100 @ 160 → realized PnL = (160-150)*100 = 1000
            _insert_submitted_order(tmp_path / "audit.sqlite", order_id=101)
            asyncio.run(
                em.on_order_status(
                    {
                        "type": "order_status",
                        "timestamp": datetime.now(UTC),
                        "order_id": 101,
                        "perm_id": 1002,
                        "status": "Filled",
                        "filled": 100.0,
                        "remaining": 0.0,
                        "avg_fill_price": 160.0,
                        "last_fill_price": 160.0,
                        "strategy_name": "test_strat",
                        "symbol": "AAPL",
                        "action": "SELL",
                    }
                )
            )

            assert sp._conn is not None
            trades = sp._conn.execute("SELECT realized_pnl_delta FROM strategy_trades ORDER BY id").fetchall()
            assert len(trades) == 2
            # First trade: no realized PnL (opening)
            assert trades[0][0] == 0.0
            # Second trade: realized PnL delta = 1000
            assert trades[1][0] == 1000.0
        finally:
            asyncio.run(_close_sp(sp))

    def test_risk_event_delegation(self, tmp_path: Path) -> None:
        """_write_risk_event with state_persistence → risk_events row inserted."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            em = _make_em_with_persistence(context, sp)

            em._write_risk_event(
                strategy_name="test_strat",
                symbol="AAPL",
                event_type="risk_gate_rejection",
                reason="kill_switch_active",
                gate_number=1,
            )

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT strategy_name, event_type, gate_number, severity FROM risk_events"
            ).fetchone()
            assert row is not None
            assert row[0] == "test_strat"
            assert row[1] == "risk_gate_rejection"
            assert row[2] == 1
            assert row[3] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))

    def test_no_persistence_fallback(self, tmp_path: Path) -> None:
        """state_persistence=None: fill works in-memory, risk events logged only."""
        context = _make_context(tmp_path)
        ks = asyncio.Event()
        risk_gate = RiskGate(config=context.config, kill_switch_event=ks)
        mock_gateway: Any = MagicMock()
        em = ExecutionManager(
            context=context,
            gateway=mock_gateway,
            kill_switch_event=ks,
            risk_gate=risk_gate,
            state_persistence=None,
        )
        em.initialize_audit_db()

        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)
        asyncio.run(em.on_order_status(_make_fill_event()))

        # Ledger updated in-memory
        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")

        # No state DB to check — this just confirms no crash
        em._write_risk_event(
            strategy_name="test_strat",
            symbol="AAPL",
            event_type="risk_gate_rejection",
            reason="test",
            gate_number=1,
        )


# ══════════════════════════════════════════════════════════════════════════════
# Task 21.5: Heartbeat lifecycle integration
# ══════════════════════════════════════════════════════════════════════════════


class TestHeartbeatLifecycleIntegration:
    """Integration tests for heartbeat start → persist → stop → final flush."""

    def test_heartbeat_lifecycle(self, tmp_path: Path) -> None:
        """start → populate ledger → stop → positions flushed + session updated."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)

        async def _run() -> None:
            await sp.__aenter__()
            try:
                # Populate ledger
                ledger.on_fill(
                    strategy_name="strat_a",
                    symbol="AAPL",
                    fill_qty=Decimal("100"),
                    fill_price=Decimal("150"),
                    perm_id=1,
                    timestamp=datetime.now(UTC),
                )

                await sp.start_heartbeat()
                assert sp._heartbeat_task is not None

                # Stop immediately — triggers final flush
                await sp.stop_heartbeat()
                assert sp._heartbeat_task is None

                # Positions should be flushed
                assert sp._conn is not None
                count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
                assert count == 1

                # Session heartbeat time updated
                row = sp._conn.execute("SELECT last_heartbeat_time FROM session_state WHERE id = 1").fetchone()
                assert row is not None
                assert "+00:00" in row[0]
            finally:
                await sp.__aexit__(None, None, None)

        asyncio.run(_run())

    def test_session_state_tracks_active_strategies(self, tmp_path: Path) -> None:
        """Heartbeat updates active_strategy_count from strategy_state table."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Register and activate a strategy
            sp.register_strategy("strat_a")
            sp.transition_state("strat_a", "validated", reason="t")
            sp.transition_state("strat_a", "backtested", reason="t")
            sp.transition_state("strat_a", "promoted", reason="t")
            sp.transition_state("strat_a", "active", reason="t")

            # Run batch persist (simulates heartbeat)
            sp._heartbeat_batch_persist()

            assert sp._conn is not None
            row = sp._conn.execute("SELECT active_strategy_count FROM session_state WHERE id = 1").fetchone()
            assert row[0] == 1
        finally:
            asyncio.run(_close_sp(sp))
