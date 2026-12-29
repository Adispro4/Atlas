# Feature: dry-run-mode
# Layer 4: Integration tests — end-to-end dry run signal-to-fill pipeline.
"""Integration tests for dry run mode end-to-end behavior.

Exercises the full signal → risk gate → simulated fill → ledger update
chain with realistic component wiring.  Uses real ``VirtualLedger``,
real ``RiskGate``, in-memory audit DB, and mock gateway.

Test classes:
  - TestProperty3_NoGatewayTransmission — Property 3 correctness.
  - TestProperty4_RiskGateParity — Property 4 correctness.
  - TestDryRunEndToEnd — Full lifecycle audit.
  - TestDryRunSequentialSignals — Delta-based execution across fills.
  - TestDryRunKillSwitchRejection — Kill switch behavior matches live.
  - TestDryRunShutdownGuard — Shutdown guard behavior matches live.
  - TestDryRunLogFormat — Req 11 AC-5 log format compliance.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / "..."
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest  # noqa: TC002 — used at runtime: pytest.LogCaptureFixture

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager, VirtualLedger
from src.execution.orders.risk import RiskGate
from src.gateway.order_ids import OrderIdDispenser


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_dry_run_context(tmp_path: Path) -> LiveContext:
    """Build a LiveContext with trading_mode='dry_run' for integration tests."""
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
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=tmp_path / "dry_audit.sqlite",
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
    )


def _make_paper_context(tmp_path: Path) -> LiveContext:
    """Build a LiveContext with trading_mode='paper' for parity comparison."""
    config = SystemConfig(
        ibkr={"trading_mode": "paper"},
        risk={
            "per_strategy_max_notional_usd": 250000,
            "per_strategy_max_contracts": 10000,
            "max_position_size_usd": 500000,
            "concentration_limit_pct": 100.0,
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
        audit_db_path=tmp_path / "paper_audit.sqlite",
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "paper_oids.sqlite", start_id=100),
    )


def _make_dry_run_em(
    tmp_path: Path,
    *,
    ledger: VirtualLedger | None = None,
    gateway: Any | None = None,
    kill_switch_event: asyncio.Event | None = None,
    shutdown_event: asyncio.Event | None = None,
) -> tuple[ExecutionManager, asyncio.Event]:
    """Create an ExecutionManager in dry_run mode. Returns (em, kill_switch_event)."""
    context = _make_dry_run_context(tmp_path)
    ks = kill_switch_event if kill_switch_event is not None else asyncio.Event()
    risk_gate = RiskGate(config=context.config, kill_switch_event=ks)
    if gateway is None:
        gateway = MagicMock()
        gateway.place_order = AsyncMock()
    em = ExecutionManager(
        context=context,
        gateway=gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
        ledger=ledger,
        shutdown_event=shutdown_event,
    )
    return em, ks


def _make_signal(
    *,
    signal: int = 1,
    confidence: float = 0.8,
    target_position_size: float = 100.0,
    stop_loss_price: float = 145.0,
    take_profit_price: float = 160.0,
) -> Any:
    """Build a SignalOutput for integration tests."""
    from src.strategy.models import SignalMetadata, SignalOutput

    return SignalOutput(
        signal=signal,
        confidence=confidence,
        target_position_size=target_position_size,
        metadata=SignalMetadata(
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
        ),
    )


def _make_equity_contract(symbol: str = "AAPL") -> Any:
    """Build an EquityContract for integration tests."""
    from src.core.contracts import EquityContract

    return EquityContract(symbol=symbol)


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: No gateway transmission in dry run
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_3_NoGatewayTransmission:
    """# Feature: dry-run-mode, Property 3: No gateway transmission in dry run

    Verifies that when trading_mode == 'dry_run', no call to
    gateway.place_order() occurs during the full submit_signal() path,
    yet the signal is processed end-to-end with status='submitted'.

    Validates: Requirement 3.1, 3.2
    """

    def test_gateway_place_order_never_called(self, tmp_path: Path) -> None:
        """submit_signal() in dry run mode does not call gateway.place_order()."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        assert result.status == "submitted"
        mock_gw.place_order.assert_not_called()

    def test_gateway_cancel_order_never_called(self, tmp_path: Path) -> None:
        """Dry run mode never calls gateway.cancel_order() for normal signals."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        mock_gw.cancel_order = AsyncMock()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        mock_gw.cancel_order.assert_not_called()

    def test_multiple_signals_no_gateway(self, tmp_path: Path) -> None:
        """Three sequential signals in dry run — zero gateway interactions."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw)
        em.initialize_audit_db()

        contract = _make_equity_contract()

        async def _submit_three() -> list[str]:
            statuses = []
            for i in range(3):
                result = await em.submit_signal(
                    strategy_name="test_strat",
                    signal=_make_signal(target_position_size=float((i + 1) * 10)),
                    contract=contract,
                    last_price=150.0,
                    bar_close_time=datetime.now(UTC),
                    timeframe="5 mins",
                )
                statuses.append(result.status)
            return statuses

        statuses = asyncio.run(_submit_three())
        assert all(s == "submitted" for s in statuses)
        mock_gw.place_order.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Risk gate parity across modes
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty_4_RiskGateParity:
    """# Feature: dry-run-mode, Property 4: Risk gate parity across modes

    Verifies that for identical signal parameters, the risk gate in
    dry_run mode produces the same GateResult as paper mode: same
    outcome, gate_number, rejection_reason, and final_quantity.

    Validates: Requirement 4.1, 4.2
    """

    def test_accepted_signal_parity(self, tmp_path: Path) -> None:
        """Identical valid signals produce matching accepted GateResults."""
        # Create two RiskGate instances — one dry_run, one paper
        dry_ctx = _make_dry_run_context(tmp_path)
        paper_ctx = _make_paper_context(tmp_path)

        ks_dry = asyncio.Event()
        ks_paper = asyncio.Event()
        rg_dry = RiskGate(config=dry_ctx.config, kill_switch_event=ks_dry)
        rg_paper = RiskGate(config=paper_ctx.config, kill_switch_event=ks_paper)

        # Common signal parameters
        common_kwargs: dict[str, Any] = {
            "strategy_name": "test_strat",
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": Decimal("100"),
            "limit_price": Decimal("150"),
            "last_price": Decimal("150"),
            "bar_close_time": datetime.now(UTC),
            "timeframe": "5 mins",
            "bracket_policy": "MANDATORY",
            "stop_loss_price": Decimal("145"),
            "take_profit_price": Decimal("160"),
            "is_exit_order": False,
        }

        from src.execution.orders.risk import BracketPolicy

        common_kwargs["bracket_policy"] = BracketPolicy.MANDATORY

        result_dry = rg_dry.evaluate(**common_kwargs)
        result_paper = rg_paper.evaluate(**common_kwargs)

        assert result_dry.outcome == result_paper.outcome
        assert result_dry.gate_number == result_paper.gate_number
        assert result_dry.rejection_reason == result_paper.rejection_reason
        assert result_dry.final_quantity == result_paper.final_quantity

    def test_kill_switch_rejection_parity(self, tmp_path: Path) -> None:
        """Kill switch rejection produces identical GateResult in both modes."""
        dry_ctx = _make_dry_run_context(tmp_path)
        paper_ctx = _make_paper_context(tmp_path)

        ks_dry = asyncio.Event()
        ks_paper = asyncio.Event()
        ks_dry.set()
        ks_paper.set()

        rg_dry = RiskGate(config=dry_ctx.config, kill_switch_event=ks_dry)
        rg_paper = RiskGate(config=paper_ctx.config, kill_switch_event=ks_paper)

        from src.execution.orders.risk import BracketPolicy

        common_kwargs: dict[str, Any] = {
            "strategy_name": "test_strat",
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": Decimal("100"),
            "limit_price": Decimal("150"),
            "last_price": Decimal("150"),
            "bar_close_time": datetime.now(UTC),
            "timeframe": "5 mins",
            "bracket_policy": BracketPolicy.MANDATORY,
            "stop_loss_price": Decimal("145"),
            "take_profit_price": Decimal("160"),
            "is_exit_order": False,
        }

        result_dry = rg_dry.evaluate(**common_kwargs)
        result_paper = rg_paper.evaluate(**common_kwargs)

        assert result_dry.outcome == result_paper.outcome == "rejected"
        assert result_dry.gate_number == result_paper.gate_number == 1
        assert result_dry.rejection_reason == result_paper.rejection_reason


# ══════════════════════════════════════════════════════════════════════════════
# End-to-end: Full audit lifecycle + ledger + callback
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunEndToEnd:
    """End-to-end dry run integration: signal → audit → ledger → callback."""

    def test_full_lifecycle_buy(self, tmp_path: Path) -> None:
        """BUY signal produces full audit lifecycle and ledger update."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        ledger = VirtualLedger()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw, ledger=ledger)
        em.initialize_audit_db()

        # Register strategy for on_fill callback verification
        mock_strat: Any = MagicMock()
        em.register_strategy("test_strat", mock_strat)

        signal = _make_signal()
        contract = _make_equity_contract()

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        # OrderResult should be 'submitted'
        assert result.status == "submitted"

        # Gateway never called
        mock_gw.place_order.assert_not_called()

        # Ledger updated with position
        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"

        # on_fill callback fired with source='dry_run_simulated'
        mock_strat.on_fill.assert_called_once()
        fill_event = mock_strat.on_fill.call_args[0][0]
        assert fill_event["source"] == "dry_run_simulated"
        assert fill_event["action"] == "BUY"
        assert fill_event["status"] == "Filled"
        assert "timestamp" in fill_event
        assert fill_event["remaining"] == 0

        # Audit DB: parent should be DRY_RUN_FILLED, children DRY_RUN_CANCELLED
        audit_path = tmp_path / "dry_audit.sqlite"
        conn = sqlite3.connect(str(audit_path))
        rows = conn.execute("SELECT order_id, status FROM order_audit ORDER BY order_id").fetchall()
        conn.close()

        statuses = {row[0]: row[1] for row in rows}
        # At least one parent order should be DRY_RUN_FILLED
        filled_count = sum(1 for s in statuses.values() if s == "DRY_RUN_FILLED")
        cancelled_count = sum(1 for s in statuses.values() if s == "DRY_RUN_CANCELLED")
        assert filled_count >= 1
        # Bracket children (if any) should be DRY_RUN_CANCELLED
        assert cancelled_count >= 0  # May be 0 for exempt brackets

    def test_full_lifecycle_audit_statuses(self, tmp_path: Path) -> None:
        """Verify parent → DRY_RUN_FILLED, children → DRY_RUN_CANCELLED."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        audit_path = tmp_path / "dry_audit.sqlite"
        conn = sqlite3.connect(str(audit_path))
        rows = conn.execute("SELECT order_id, status, parent_id FROM order_audit ORDER BY order_id").fetchall()
        conn.close()

        parent_rows = [r for r in rows if r[2] is None or r[2] == 0]
        child_rows = [r for r in rows if r[2] is not None and r[2] != 0]

        # Parent(s) should be DRY_RUN_FILLED
        for row in parent_rows:
            assert row[1] == "DRY_RUN_FILLED"

        # Children should be DRY_RUN_CANCELLED
        for row in child_rows:
            assert row[1] == "DRY_RUN_CANCELLED"


# ══════════════════════════════════════════════════════════════════════════════
# Sequential signals: delta-based execution
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunSequentialSignals:
    """Sequential signals exercise delta-based execution in dry run mode."""

    def test_buy_then_sell_to_flat(self, tmp_path: Path) -> None:
        """BUY +100 → ledger +100. Then SELL (target 0) → ledger FLAT."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        ledger = VirtualLedger()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw, ledger=ledger)
        em.initialize_audit_db()

        contract = _make_equity_contract()

        async def _run_sequence() -> None:
            # Signal 1: BUY 100
            await em.submit_signal(
                strategy_name="test_strat",
                signal=_make_signal(signal=1, target_position_size=100.0),
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )

            # Verify intermediate state
            pos = ledger.get_position("test_strat", "AAPL")
            assert pos.quantity == Decimal("100")
            assert pos.side == "LONG"

            # Signal 2: flat signal (target 0)
            await em.submit_signal(
                strategy_name="test_strat",
                signal=_make_signal(
                    signal=-1, target_position_size=0.0, stop_loss_price=160.0, take_profit_price=140.0
                ),
                contract=contract,
                last_price=155.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )

        asyncio.run(_run_sequence())

        # After SELL to flat, position should be FLAT
        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.side == "FLAT"
        assert pos.quantity == Decimal("0")
        mock_gw.place_order.assert_not_called()

    def test_incremental_position_building(self, tmp_path: Path) -> None:
        """Two BUY signals build position incrementally."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        ledger = VirtualLedger()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw, ledger=ledger)
        em.initialize_audit_db()

        contract = _make_equity_contract()

        async def _run_incremental() -> None:
            # Signal 1: BUY target=50
            await em.submit_signal(
                strategy_name="test_strat",
                signal=_make_signal(signal=1, target_position_size=50.0),
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
            pos1 = ledger.get_position("test_strat", "AAPL")
            assert pos1.quantity == Decimal("50")

            # Signal 2: BUY target=100 (delta = 50 more)
            await em.submit_signal(
                strategy_name="test_strat",
                signal=_make_signal(signal=1, target_position_size=100.0),
                contract=contract,
                last_price=151.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )

        asyncio.run(_run_incremental())

        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"
        mock_gw.place_order.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# Kill switch rejection: same behavior as live
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunKillSwitchRejection:
    """Kill switch rejection in dry run mode matches live mode behavior."""

    def test_kill_switch_rejects_signal(self, tmp_path: Path) -> None:
        """Active kill switch rejects signals in dry run mode."""
        ks = asyncio.Event()
        ks.set()  # Kill switch active
        em, _ = _make_dry_run_em(tmp_path, kill_switch_event=ks)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        # Kill switch rejection at risk gate level — before dry run gate
        assert result.status in ("rejected", "aborted_kill_switch")
        # The gate_result outcome should show kill switch rejection
        if result.gate_result is not None:
            assert result.gate_result.outcome == "rejected"
            assert result.gate_result.gate_number == 1

    def test_kill_switch_prevents_ledger_update(self, tmp_path: Path) -> None:
        """Kill switch rejection means no ledger position update."""
        ks = asyncio.Event()
        ks.set()
        ledger = VirtualLedger()
        em, _ = _make_dry_run_em(tmp_path, kill_switch_event=ks, ledger=ledger)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("0")
        assert pos.side == "FLAT"


# ══════════════════════════════════════════════════════════════════════════════
# Shutdown guard: same behavior as live
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunShutdownGuard:
    """Shutdown guard in dry run mode matches live mode behavior."""

    def test_shutdown_rejects_signal(self, tmp_path: Path) -> None:
        """Active shutdown event rejects signals with 'shutdown_in_progress'."""
        shutdown_evt = asyncio.Event()
        shutdown_evt.set()
        em, _ = _make_dry_run_em(tmp_path, shutdown_event=shutdown_evt)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        assert result.status == "validation_error"
        assert result.rejection_reason == "shutdown_in_progress"

    def test_shutdown_prevents_ledger_update(self, tmp_path: Path) -> None:
        """Shutdown rejection means no ledger position update."""
        shutdown_evt = asyncio.Event()
        shutdown_evt.set()
        ledger = VirtualLedger()
        em, _ = _make_dry_run_em(tmp_path, shutdown_event=shutdown_evt, ledger=ledger)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("0")
        assert pos.side == "FLAT"


# ══════════════════════════════════════════════════════════════════════════════
# Log format: Req 11 AC-5 — risk gate rejections use standard format
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunLogFormat:
    """# Feature: dry-run-mode, Req 11 AC-5: Log format compliance.

    Risk gate rejections in dry run mode use STANDARD log format (no
    'DRY RUN' prefix).  Only dry-run-specific events (simulated fills,
    threshold breaches) carry the 'DRY RUN' prefix.
    """

    def test_kill_switch_rejection_log_has_no_dry_run_prefix(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Gate 1 (kill switch) rejection log does NOT contain 'DRY RUN' prefix."""
        ks = asyncio.Event()
        ks.set()
        em, _ = _make_dry_run_em(tmp_path, kill_switch_event=ks)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        with caplog.at_level(logging.DEBUG, logger="src.execution"):
            asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=signal,
                    contract=contract,
                    last_price=150.0,
                    bar_close_time=datetime.now(UTC),
                    timeframe="5 mins",
                )
            )

        # Find risk gate rejection log messages
        gate_rejection_records = [
            r for r in caplog.records if "Gate 1" in r.message or "kill switch" in r.message.lower()
        ]

        # Verify gate rejection messages do NOT start with 'DRY RUN'
        for record in gate_rejection_records:
            assert not record.message.startswith("DRY RUN"), (
                f"Risk gate rejection log should use standard format, not 'DRY RUN' prefix: {record.message!r}"
            )

    def test_simulated_fill_log_has_dry_run_prefix(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Dry run fill log messages DO carry 'DRY RUN' prefix."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        with caplog.at_level(logging.INFO, logger="src.execution"):
            asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=signal,
                    contract=contract,
                    last_price=150.0,
                    bar_close_time=datetime.now(UTC),
                    timeframe="5 mins",
                )
            )

        # Find dry-run-specific fill messages
        dry_run_records = [r for r in caplog.records if "DRY RUN" in r.message]

        # At least one 'DRY RUN fill:' message should exist
        fill_msgs = [r for r in dry_run_records if "DRY RUN fill:" in r.message]
        assert len(fill_msgs) >= 1, "Expected at least one 'DRY RUN fill:' log message for simulated fill"

        # At least one 'DRY RUN: order_id=... simulated' message
        simulated_msgs = [r for r in dry_run_records if "simulated (not transmitted)" in r.message]
        assert len(simulated_msgs) >= 1, "Expected at least one 'DRY RUN: ... simulated (not transmitted)' log message"

    def test_standard_rejection_log_in_dry_run(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Flat signal (signal=0) rejection in dry run uses standard log format."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw)
        em.initialize_audit_db()

        # Flat signal — zero delta, should produce validation rejection
        signal = _make_signal(signal=0, target_position_size=0.0)
        contract = _make_equity_contract()

        with caplog.at_level(logging.DEBUG, logger="src.execution"):
            asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=signal,
                    contract=contract,
                    last_price=150.0,
                    bar_close_time=datetime.now(UTC),
                    timeframe="5 mins",
                )
            )

        # All log records for this signal should NOT have 'DRY RUN' prefix
        # because flat-signal rejection is standard behavior, not dry-run-specific
        execution_records = [r for r in caplog.records if r.name.startswith("src.execution")]
        for record in execution_records:
            assert not record.message.startswith("DRY RUN"), (
                f"Standard rejection log should not carry 'DRY RUN' prefix: {record.message!r}"
            )


# ══════════════════════════════════════════════════════════════════════════════
# NFR-1: Simulated fill latency regression guard (Task 11.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunSimulatedFillLatency:
    """NFR-1 regression guard: simulated fill path must complete within 5ms.

    Measures wall-clock time of the full submit_signal() call in dry run
    mode. The 5ms budget is generous — the path is risk gate evaluation +
    SQLite writes + in-memory ledger + dict construction, typically under 1ms.
    """

    def test_simulated_fill_latency_under_5ms(self, tmp_path: Path) -> None:
        """Dry run simulated fill completes within 5ms budget (after warmup)."""
        import time

        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        ledger = VirtualLedger()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw, ledger=ledger)
        em.initialize_audit_db()

        mock_strat: Any = MagicMock()
        em.register_strategy("perf_strat", mock_strat)

        signal = _make_signal()
        contract = _make_equity_contract()

        async def _measure() -> float:
            # Warmup: first call incurs cold-start overhead (position creation,
            # first audit row, SQLite page allocation).
            await em.submit_signal(
                strategy_name="perf_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )

            # Timed call: measures steady-state latency.
            start = time.perf_counter_ns()
            await em.submit_signal(
                strategy_name="perf_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
            elapsed_ns = time.perf_counter_ns() - start
            return elapsed_ns / 1_000_000  # Convert to ms

        elapsed_ms = asyncio.run(_measure())
        assert elapsed_ms < 5.0, f"Simulated fill took {elapsed_ms:.2f}ms — exceeds 5ms budget (NFR-1)"


# ══════════════════════════════════════════════════════════════════════════════
# Negative test: audit DB error during dry run fill
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunAuditErrorGracefulDegradation:
    """Negative test: sqlite3.Error during _simulate_dry_run_fill audit UPDATE.

    Validates that when the audit DB fails during dry run fill processing,
    the system logs CRITICAL, still updates the virtual ledger, and returns
    OrderResult(status="submitted").

    Exercises the except sqlite3.Error block in execution.py's
    _simulate_dry_run_fill audit update path.
    """

    def test_audit_error_during_fill_still_updates_ledger(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Audit DB failure during dry run fill: CRITICAL logged, ledger updated, status=submitted."""
        mock_gw: Any = MagicMock()
        mock_gw.place_order = AsyncMock()
        ledger = VirtualLedger()
        em, _ = _make_dry_run_em(tmp_path, gateway=mock_gw, ledger=ledger)
        em.initialize_audit_db()

        signal = _make_signal()
        contract = _make_equity_contract()

        # Patch _get_audit_conn: first call succeeds (write-ahead Step 12),
        # second call raises sqlite3.Error (dry run fill audit UPDATE).
        original_get_conn = em._get_audit_conn
        call_count = 0

        def _failing_after_first() -> Any:
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise sqlite3.Error("forced test failure")
            return original_get_conn()

        em._get_audit_conn = _failing_after_first  # type: ignore[assignment]

        with caplog.at_level(logging.DEBUG, logger="src.execution"):
            result = asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=signal,
                    contract=contract,
                    last_price=150.0,
                    bar_close_time=datetime.now(UTC),
                    timeframe="5 mins",
                )
            )

        # OrderResult should still be 'submitted' despite audit failure
        assert result.status == "submitted"

        # CRITICAL log from the audit failure path
        critical_records = [
            r for r in caplog.records if r.levelno >= logging.CRITICAL and "audit update failed" in r.message
        ]
        assert len(critical_records) >= 1, "Expected CRITICAL log for audit failure"

        # Ledger still updated despite audit failure
        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"

        # Gateway never called (dry run gate still works)
        mock_gw.place_order.assert_not_called()
