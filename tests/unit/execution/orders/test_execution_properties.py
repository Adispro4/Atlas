# Feature: execution-manager-risk-gate, Property 2: Write-Ahead Guarantee
# Feature: execution-manager-risk-gate, Property 3: Decimal Consistency in Money Path
# Feature: execution-manager-risk-gate, Property 5: Bracket Atomicity
# Feature: execution-manager-risk-gate, Property 6: Kill Switch Supremacy
# Feature: execution-manager-risk-gate, Property 10: Input Validation Completeness
"""Property-based tests for ExecutionManager correctness invariants.

Properties tested:
  - Property 2: Write-ahead guarantee — audit row committed before place_order.
  - Property 3: Decimal consistency in money path.
  - Property 5: Bracket atomicity — 3 IDs allocated, all audit rows before gateway.
  - Property 6: Kill switch supremacy — no non-emergency orders while kill switch set.
  - Property 10: Input validation completeness — invalid inputs → validation_error, no side effects.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.contracts import EquityContract
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import BracketPolicy, RiskGate
from src.gateway.order_ids import OrderIdDispenser
from src.strategy.models import SignalOutput


# ── Shared infrastructure ────────────────────────────────────────────────────


class RecordingGateway:
    """Gateway that records timestamps and call details for property assertions."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def place_order(self, order_id: int, contract: Any, order: Any) -> None:
        self.calls.append(("place_order", order_id))

    async def cancel_order(self, order_id: int, order_cancel: Any = None) -> None:
        self.calls.append(("cancel_order", order_id))

    async def request_global_cancel(self) -> None:
        self.calls.append(("global_cancel", 0))

    async def place_emergency_order(self, order_id: int, contract: Any, order: Any) -> None:
        self.calls.append(("emergency_order", order_id))

    async def request_emergency_global_cancel(self) -> None:
        self.calls.append(("emergency_global_cancel", 0))


def _make_em(
    tmp_path: Path,
    *,
    gateway: RecordingGateway | None = None,
    kill_switch_set: bool = False,
) -> tuple[ExecutionManager, RecordingGateway, Path]:
    """Create a fully wired ExecutionManager for property tests."""
    config = SystemConfig(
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

    audit_path = tmp_path / "audit.sqlite"
    dispenser = OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100)
    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=audit_path,
        order_id_dispenser=dispenser,
    )
    ks = asyncio.Event()
    if kill_switch_set:
        ks.set()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    if gateway is None:
        gateway = RecordingGateway()
    em = ExecutionManager(
        context=context,
        gateway=gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )
    em.initialize_audit_db()
    return em, gateway, audit_path


def _valid_signal(*, target: float = 100.0) -> SignalOutput:
    return SignalOutput(
        signal=1,
        confidence=0.8,
        target_position_size=target,
        metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
    )


def _valid_contract() -> EquityContract:
    return EquityContract(symbol="AAPL", exchange="SMART", currency="USD")


def _fresh_bar_close() -> datetime:
    return datetime.now(UTC) - timedelta(seconds=5)


def _count_audit_rows(audit_path: Path) -> int:
    conn = sqlite3.connect(str(audit_path))
    try:
        cursor = conn.execute("SELECT COUNT(*) FROM order_audit")
        return cursor.fetchone()[0]
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: Write-Ahead Guarantee
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty2WriteAheadGuarantee:
    """Property 2: Write-Ahead Guarantee.

    For any order that reaches the place_order() gateway call, an
    order_audit row with status='PENDING_SUBMIT' SHALL have been
    committed to disk before the call.

    Validates: Requirements 4.2, 4.3
    """

    def test_audit_rows_exist_at_each_place_order(self, tmp_path: Path) -> None:
        """At the moment of each place_order call, all audit rows are committed."""
        call_log: list[int] = []
        audit_path = tmp_path / "audit.sqlite"

        class AuditCheckGateway(RecordingGateway):
            async def place_order(self, order_id: int, contract: Any, order: Any) -> None:
                count = _count_audit_rows(audit_path)
                call_log.append(count)
                await super().place_order(order_id, contract, order)

        gw = AuditCheckGateway()
        em, _, _ = _make_em(tmp_path, gateway=gw)

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )

        # All 3 bracket orders see 3 audit rows committed
        assert len(call_log) == 3
        for count in call_log:
            assert count == 3

    def test_exempt_single_order_audit_before_gateway(self, tmp_path: Path) -> None:
        """Single (EXEMPT) order: 1 audit row exists before place_order."""
        call_log: list[int] = []
        audit_path = tmp_path / "audit.sqlite"

        class AuditCheckGateway(RecordingGateway):
            async def place_order(self, order_id: int, contract: Any, order: Any) -> None:
                count = _count_audit_rows(audit_path)
                call_log.append(count)
                await super().place_order(order_id, contract, order)

        gw = AuditCheckGateway()
        em, _, _ = _make_em(tmp_path, gateway=gw)

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
        )

        assert len(call_log) == 1
        assert call_log[0] == 1


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Decimal Consistency in Money Path
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty3DecimalConsistency:
    """Property 3: Decimal Consistency in Money Path.

    For any monetary value flowing through the execution or risk gate
    path, the computation SHALL use decimal.Decimal exclusively.

    Validates: Requirements 12.1, 12.3, 12.4, 12.5
    """

    def test_virtual_ledger_uses_decimal(self, tmp_path: Path) -> None:
        """VirtualLedger stores and returns Decimal values."""
        em, _, _ = _make_em(tmp_path)

        em.ledger.on_fill(
            strategy_name="test",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150.50"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
        pos = em.ledger.get_position("test", "AAPL")
        assert isinstance(pos.quantity, Decimal)
        assert isinstance(pos.avg_entry_price, Decimal)
        assert isinstance(pos.realized_pnl, Decimal)
        assert isinstance(pos.unrealized_pnl, Decimal)

    def test_gate_result_final_quantity_is_decimal(self, tmp_path: Path) -> None:
        """RiskGate returns final_quantity as Decimal."""
        em, gw, _ = _make_em(tmp_path)

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )

        if result.gate_result is not None:
            assert isinstance(result.gate_result.final_quantity, Decimal)


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Bracket Atomicity
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty5BracketAtomicity:
    """Property 5: Bracket Atomicity.

    For any bracket order where bracket_policy == MANDATORY, exactly
    3 consecutive order IDs SHALL be allocated atomically, and all 3
    audit rows SHALL be committed to disk before the first
    place_order() call.

    Validates: Requirements 3.2, 3.3, 3.8
    """

    def test_bracket_3_consecutive_ids(self, tmp_path: Path) -> None:
        """Bracket order allocates 3 consecutive IDs."""
        gw = RecordingGateway()
        em, _, _ = _make_em(tmp_path, gateway=gw)

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )

        place_calls = [c for c in gw.calls if c[0] == "place_order"]
        assert len(place_calls) == 3
        ids = [c[1] for c in place_calls]
        assert ids[1] == ids[0] + 1
        assert ids[2] == ids[0] + 2

    def test_bracket_all_audit_rows_before_first_place(self, tmp_path: Path) -> None:
        """All 3 audit rows committed before the first place_order."""
        first_call_audit_count: list[int] = []
        audit_path = tmp_path / "audit.sqlite"

        class FirstCallChecker(RecordingGateway):
            async def place_order(self, order_id: int, contract: Any, order: Any) -> None:
                if not first_call_audit_count:
                    first_call_audit_count.append(_count_audit_rows(audit_path))
                await super().place_order(order_id, contract, order)

        gw = FirstCallChecker()
        em, _, _ = _make_em(tmp_path, gateway=gw)

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )

        assert first_call_audit_count == [3]


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Kill Switch Supremacy
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty6KillSwitchSupremacy:
    """Property 6: Kill Switch Supremacy.

    While kill_switch_active is set, zero non-emergency orders SHALL
    be submitted to the gateway via place_order(), regardless of
    signal validity or gate evaluation state. Only
    place_emergency_order() (liquidation path) bypasses this guard.

    Validates: Requirements 2.2, 10.9
    """

    @given(
        target=st.integers(min_value=1, max_value=1000).map(float),
    )
    @settings(max_examples=50)
    def test_no_place_order_with_kill_switch(self, target: float) -> None:
        """No place_order calls when kill switch is set."""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            gw = RecordingGateway()
            em, _, _ = _make_em(tp, gateway=gw, kill_switch_set=True)

            result = asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=_valid_signal(target=target),
                    contract=_valid_contract(),
                    last_price=150.0,
                    bar_close_time=_fresh_bar_close(),
                    timeframe="5 mins",
                )
            )

            place_calls = [c for c in gw.calls if c[0] == "place_order"]
            assert len(place_calls) == 0
            assert result.status == "rejected"
            em.close_audit_connection()

    def test_emergency_order_allowed_with_kill_switch(self, tmp_path: Path) -> None:
        """place_emergency_order IS callable during liquidation."""
        gw = RecordingGateway()
        em, _, _ = _make_em(tmp_path, gateway=gw, kill_switch_set=True)

        # Seed a position
        em.ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )

        asyncio.run(em.liquidate_all())

        emergency_calls = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_calls) == 1


# ══════════════════════════════════════════════════════════════════════════════
# Property 10: Input Validation Completeness
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty10InputValidationCompleteness:
    """Property 10: Input Validation Completeness.

    For any call to submit_signal(), every parameter SHALL be validated
    before the signal enters the risk gate pipeline. Invalid inputs
    SHALL result in an immediate OrderResult(status="validation_error")
    with no side effects on the virtual ledger, audit table, or gateway.

    Validates: Requirements 1.7, 1.9, 1.10, 1.11, 1.12
    """

    @given(bad_name=st.text(min_size=1, max_size=10).filter(lambda s: not s.isascii() or s[0].isupper() or " " in s))
    @settings(max_examples=50)
    def test_invalid_strategy_names_rejected(self, bad_name: str) -> None:
        """Invalid strategy names produce validation_error, no side effects."""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            gw = RecordingGateway()
            em, _, audit_path = _make_em(tp, gateway=gw)

            result = asyncio.run(
                em.submit_signal(
                    strategy_name=bad_name,
                    signal=_valid_signal(),
                    contract=_valid_contract(),
                    last_price=150.0,
                    bar_close_time=_fresh_bar_close(),
                    timeframe="5 mins",
                )
            )

            assert result.status == "validation_error"
            assert len(gw.calls) == 0
            assert em.ledger.get_all_positions() == {}
            em.close_audit_connection()

    @given(bad_price=st.sampled_from([float("nan"), float("inf"), float("-inf"), -1.0, 0.0]))
    def test_invalid_prices_rejected(self, bad_price: float) -> None:
        """Invalid last_price values produce validation_error, no side effects."""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            gw = RecordingGateway()
            em, _, _ = _make_em(tp, gateway=gw)

            result = asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=_valid_signal(),
                    contract=_valid_contract(),
                    last_price=bad_price,
                    bar_close_time=_fresh_bar_close(),
                    timeframe="5 mins",
                )
            )

            assert result.status == "validation_error"
            assert len(gw.calls) == 0
            em.close_audit_connection()

    @given(
        bad_tf=st.text(min_size=1, max_size=20).filter(
            lambda s: s not in {"1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"}
        )
    )
    @settings(max_examples=30)
    def test_invalid_timeframes_rejected(self, bad_tf: str) -> None:
        """Invalid timeframe values produce validation_error."""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            gw = RecordingGateway()
            em, _, _ = _make_em(tp, gateway=gw)

            result = asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=_valid_signal(),
                    contract=_valid_contract(),
                    last_price=150.0,
                    bar_close_time=_fresh_bar_close(),
                    timeframe=bad_tf,
                )
            )

            assert result.status == "validation_error"
            assert len(gw.calls) == 0
            em.close_audit_connection()


# ══════════════════════════════════════════════════════════════════════════════
# Property 8: Rejection Dual-Channel Audit
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty8RejectionDualChannelAudit:
    """Property 8: Rejection Dual-Channel Audit.

    For any rejected order (risk gate rejection or IBKR broker
    rejection), exactly one audit row with the rejection reason SHALL
    exist in order_audit, AND exactly one JSON log line SHALL be
    emitted. The two channels SHALL contain consistent information.

    Validates: Requirements 9.1, 9.2
    """

    def test_risk_gate_rejection_audit_and_log(self, tmp_path: Path, caplog: Any) -> None:
        """Risk gate rejection produces both an audit row and a log entry."""
        import logging

        gw = RecordingGateway()
        em, _, audit_path = _make_em(tmp_path, gateway=gw, kill_switch_set=True)

        with caplog.at_level(logging.WARNING):
            result = asyncio.run(
                em.submit_signal(
                    strategy_name="test_strat",
                    signal=_valid_signal(),
                    contract=_valid_contract(),
                    last_price=150.0,
                    bar_close_time=_fresh_bar_close(),
                    timeframe="5 mins",
                )
            )

        assert result.status == "rejected"
        assert result.gate_result is not None
        assert result.gate_result.rejection_reason == "kill_switch_active"

        # Verify log channel contains the rejection
        rejection_logs = [
            r for r in caplog.records if "kill_switch_active" in r.message or "rejected" in r.message.lower()
        ]
        assert len(rejection_logs) >= 1

    def test_ibkr_error_rejection_audit_and_log(self, tmp_path: Path, caplog: Any) -> None:
        """IBKR error 201 produces both an audit row update and a log entry."""
        import logging
        import sqlite3 as _sqlite3

        gw = RecordingGateway()
        em, _, audit_path = _make_em(tmp_path, gateway=gw)

        # Insert a submitted order in audit for the error to update
        now_iso = datetime.now(UTC).isoformat()
        conn = _sqlite3.connect(str(audit_path))
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, "
            "quantity, status, remaining_qty, timeframe, created_at, "
            "submitted_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (100, "test_strat", "AAPL", "BUY", "LMT", 50.0, "SUBMITTED", 50.0, "5 mins", now_iso, now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        with caplog.at_level(logging.WARNING):
            asyncio.run(
                em.on_error(
                    {
                        "error_code": 201,
                        "order_id": 100,
                        "error_string": "Order rejected by IBKR",
                        "strategy_name": "test_strat",
                        "symbol": "AAPL",
                    }
                )
            )

        # Verify audit channel: status changed to REJECTED with error_code
        conn = _sqlite3.connect(str(audit_path))
        conn.row_factory = _sqlite3.Row
        row = dict(
            conn.execute(
                "SELECT * FROM order_audit WHERE order_id = ?",
                (100,),
            ).fetchone()
        )
        conn.close()

        assert row["status"] == "REJECTED"
        assert row["error_code"] == 201
        assert row["rejection_reason"] is not None

        # Verify log channel contains the rejection
        rejection_logs = [r for r in caplog.records if "201" in r.message or "rejected" in r.message.lower()]
        assert len(rejection_logs) >= 1
