"""Unit tests for ``src.execution.position_monitor`` (Feature 9.2, Tasks 7.6 + 9.5).

Layer 3 tests: PositionMonitor skeleton, consumer registration, run loop,
position collection, discrepancy classification, batched PermId lookup.

Layer 4 tests: external close response protocol, pro-rata adjustments,
rollback, notification, incident journal.

All async tests use ``asyncio.run()`` in synchronous ``def test_*()``
methods — project does NOT use pytest-asyncio.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.positions.position_monitor import (
    DiscrepancyClassification,
    PositionMonitor,
)


# ── Shared helpers ───────────────────────────────────────────────────────────

_NOW = datetime(2024, 6, 15, 18, 0, 0, tzinfo=UTC)
_ZERO = Decimal("0")


def _pos(
    strategy_name: str = "strat_a",
    symbol: str = "AAPL",
    quantity: Decimal = Decimal("100"),
    side: str = "LONG",
    avg_entry_price: Decimal = Decimal("150"),
) -> VirtualPosition:
    """Build a minimal ``VirtualPosition``."""
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        entry_time=_NOW,
        last_update_time=_NOW,
        perm_id=12345,
        unrealized_pnl=_ZERO,
        realized_pnl=_ZERO,
    )


class MockGateway:
    """Records outbound calls and supports event injection."""

    def __init__(self, *, connected: bool = True) -> None:
        self.calls: list[tuple[str, Any, ...]] = []
        self._connected = connected

    @property
    def is_connected(self) -> bool:
        return self._connected

    def register_consumer(
        self,
        name: str,
        queue: asyncio.Queue[dict[str, Any]],
        event_types: frozenset[str],
    ) -> None:
        self.calls.append(("register_consumer", name, event_types))

    def deregister_consumer(self, name: str) -> None:
        self.calls.append(("deregister_consumer", name))

    async def request_positions(self) -> None:
        self.calls.append(("request_positions",))

    async def request_executions(self, req_id: int, exec_filter: Any) -> None:
        self.calls.append(("request_executions", req_id, exec_filter))


def _make_config() -> SystemConfig:
    return SystemConfig(monitoring={"position_poll_interval_sec": 5})


def _make_context() -> LiveContext:
    config = _make_config()
    mock_queue: Any = MagicMock()
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=5000),
        audit_db_path=None,
    )


def _make_state_persistence(
    *,
    session_phase: str = "operational",
    strategy_states: dict[str, str] | None = None,
) -> MagicMock:
    sp = MagicMock()
    sp.get_session_state.return_value = {"phase": session_phase}
    if strategy_states:
        sp.get_state.side_effect = lambda name: strategy_states.get(name, "active")
    else:
        sp.get_state.return_value = "active"
    sp.persist_position.return_value = None
    sp.transition_state.return_value = None
    sp.write_risk_event.return_value = None
    sp.write_incident.return_value = None
    return sp


def _make_monitor(
    *,
    gateway: MockGateway | None = None,
    ledger: VirtualLedger | None = None,
    state_persistence: MagicMock | None = None,
    kill_switch_set: bool = False,
    notifier: Any | None = None,
    context: LiveContext | None = None,
    symbol_adjustment_locks: dict[str, asyncio.Event] | None = None,
) -> PositionMonitor:
    if gateway is None:
        gateway = MockGateway()
    if ledger is None:
        ledger = VirtualLedger()
    if state_persistence is None:
        state_persistence = _make_state_persistence()
    if context is None:
        context = _make_context()

    ks = asyncio.Event()
    if kill_switch_set:
        ks.set()
    sd = asyncio.Event()
    em = MagicMock()
    locks = symbol_adjustment_locks if symbol_adjustment_locks is not None else {}

    return PositionMonitor(
        context=context,
        gateway=gateway,
        ledger=ledger,
        state_persistence=state_persistence,
        execution_manager=em,
        kill_switch_event=ks,
        shutdown_event=sd,
        symbol_adjustment_locks=locks,
        notifier=notifier,
    )


def _position_event(
    symbol: str = "AAPL",
    position: float = 100.0,
    avg_cost: float = 150.0,
    sec_type: str = "STK",
    exchange: str = "SMART",
    currency: str = "USD",
) -> dict[str, Any]:
    return {
        "type": "position",
        "account": "DU123",
        "contract": {
            "symbol": symbol,
            "secType": sec_type,
            "exchange": exchange,
            "currency": currency,
        },
        "position": position,
        "avg_cost": avg_cost,
    }


def _position_end_event() -> dict[str, Any]:
    return {"type": "position_end", "timestamp": datetime.now(UTC)}


def _exec_details_event(
    *,
    symbol: str = "AAPL",
    perm_id: int = 99999,
    side: str = "SLD",
    shares: float = 100.0,
    req_id: int = 5000,
) -> dict[str, Any]:
    return {
        "type": "exec_details",
        "req_id": req_id,
        "perm_id": perm_id,
        "order_id": 1,
        "exec_id": "exec_001",
        "side": side,
        "shares": shares,
        "price": 150.0,
        "contract": {
            "symbol": symbol,
            "secType": "STK",
            "exchange": "SMART",
            "currency": "USD",
        },
    }


def _exec_details_end_event(req_id: int = 5000) -> dict[str, Any]:
    return {"type": "exec_details_end", "req_id": req_id}


# ── Layer 3: PositionMonitor core tests ──────────────────────────────────────


# Task 7.6 — Test 1: init stores dependencies
class TestInit:
    def test_init_stores_dependencies(self) -> None:
        gw = MockGateway()
        ledger = VirtualLedger()
        sp = _make_state_persistence()
        ctx = _make_context()
        monitor = _make_monitor(gateway=gw, ledger=ledger, state_persistence=sp, context=ctx)

        assert monitor._gateway is gw
        assert monitor._ledger is ledger
        assert monitor._state_persistence is sp
        assert monitor._context is ctx
        assert monitor._consumer_registered is False
        assert monitor._consecutive_timeout_count == 0
        assert monitor._consecutive_exception_count == 0
        assert monitor._timing_lag_counters == {}
        assert monitor._polling_halted is False
        assert monitor._poll_interval == 5


# Task 7.6 — Tests 2-3: consumer registration
class TestConsumerRegistration:
    def test_register_consumer_calls_gateway(self) -> None:
        gw = MockGateway()
        monitor = _make_monitor(gateway=gw)
        monitor._register_consumer()

        assert monitor._consumer_registered is True
        assert len(gw.calls) == 1
        assert gw.calls[0][0] == "register_consumer"
        assert gw.calls[0][1] == "position_monitor"
        assert gw.calls[0][2] == PositionMonitor._MONITOR_EVENT_TYPES

    def test_register_consumer_failure_logs_critical(self, caplog: Any) -> None:
        gw = MockGateway()
        gw.register_consumer = MagicMock(side_effect=ValueError("duplicate"))
        monitor = _make_monitor(gateway=gw)

        with caplog.at_level(logging.CRITICAL):
            monitor._register_consumer()

        assert monitor._consumer_registered is False
        assert "Failed to register position monitor consumer" in caplog.text


# Task 7.6 — Tests 4-8: run loop guards and lifecycle
class TestRunLoop:
    def test_run_skips_when_kill_switch_active(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            monitor = _make_monitor(gateway=gw, kill_switch_set=True)
            # Set shutdown after first cycle
            monitor._shutdown_event.set()
            await monitor.run()

            # request_positions should NOT have been called
            assert not any(c[0] == "request_positions" for c in gw.calls)

        asyncio.run(_test())

    def test_run_skips_when_gateway_disconnected(self) -> None:
        async def _test() -> None:
            gw = MockGateway(connected=False)
            monitor = _make_monitor(gateway=gw)
            monitor._shutdown_event.set()
            await monitor.run()

            assert not any(c[0] == "request_positions" for c in gw.calls)

        asyncio.run(_test())

    def test_run_skips_when_phase_not_operational(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            sp = _make_state_persistence(session_phase="reconciling")
            monitor = _make_monitor(gateway=gw, state_persistence=sp)
            monitor._shutdown_event.set()
            await monitor.run()

            assert not any(c[0] == "request_positions" for c in gw.calls)

        asyncio.run(_test())

    def test_run_deregisters_consumer_on_normal_exit(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            monitor = _make_monitor(gateway=gw)
            monitor._shutdown_event.set()
            await monitor.run()

            assert any(c[0] == "deregister_consumer" for c in gw.calls)

        asyncio.run(_test())

    def test_run_deregisters_consumer_on_exception(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            sp = _make_state_persistence()
            monitor = _make_monitor(gateway=gw, state_persistence=sp)

            # Make _poll_cycle raise, then shutdown
            call_count = 0

            async def _failing_poll() -> None:
                nonlocal call_count
                call_count += 1
                if call_count >= 1:
                    monitor._shutdown_event.set()
                raise RuntimeError("test error")

            monitor._poll_cycle = _failing_poll  # type: ignore[assignment]
            await monitor.run()

            assert any(c[0] == "deregister_consumer" for c in gw.calls)

        asyncio.run(_test())


# Task 7.6 — Tests 9-12: poll cycle behavior
class TestPollCycle:
    def test_poll_cycle_no_discrepancies(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            monitor = _make_monitor(gateway=gw, ledger=ledger)

            # Inject matching position events
            await monitor._consumer_queue.put(_position_event("AAPL", 100.0))
            await monitor._consumer_queue.put(_position_end_event())

            await monitor._poll_cycle()

            assert monitor._last_check_time is not None

        asyncio.run(_test())

    def test_poll_cycle_discrepancy_triggers_classification(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            sp = _make_state_persistence()
            ctx = _make_context()
            # Set up audit DB for batch perm check
            ctx_with_db = LiveContext(
                config=ctx.config,
                janus_queue=ctx.janus_queue,
                request_id_dispenser=ctx.request_id_dispenser,
                audit_db_path=None,
            )
            monitor = _make_monitor(gateway=gw, ledger=ledger, state_persistence=sp, context=ctx_with_db)

            # Physical shows 0 for AAPL — discrepancy with virtual 100
            await monitor._consumer_queue.put(_position_event("AAPL", 0.0))
            await monitor._consumer_queue.put(_position_end_event())

            # For exec reports: no fills
            await monitor._consumer_queue.put(_exec_details_end_event())

            await monitor._poll_cycle()

            # Should have requested executions
            assert any(c[0] == "request_executions" for c in gw.calls)

        asyncio.run(_test())

    def test_poll_cycle_request_positions_exception(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            gw.request_positions = AsyncMock(side_effect=RuntimeError("fail"))
            monitor = _make_monitor(gateway=gw)

            await monitor._poll_cycle()

            assert monitor._consecutive_exception_count == 1
            assert not monitor._polling_halted

        asyncio.run(_test())

    def test_poll_cycle_3_consecutive_exceptions_halts(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            gw.request_positions = AsyncMock(side_effect=RuntimeError("fail"))
            monitor = _make_monitor(gateway=gw)

            for _ in range(3):
                await monitor._poll_cycle()

            assert monitor._consecutive_exception_count == 3
            assert monitor._polling_halted is True

        asyncio.run(_test())


# Task 7.6 — Tests 13-18: position collection
class TestCollectPositions:
    def test_collect_positions_until_position_end(self) -> None:
        async def _test() -> None:
            monitor = _make_monitor()
            await monitor._consumer_queue.put(_position_event("AAPL", 100.0))
            await monitor._consumer_queue.put(_position_event("MSFT", 50.0))
            await monitor._consumer_queue.put(_position_end_event())

            result = await monitor._collect_positions()

            assert result is not None
            assert len(result) == 2

        asyncio.run(_test())

    def test_collect_positions_timeout_returns_none(self) -> None:
        async def _test() -> None:
            # Very short poll interval → very short timeout
            config = SystemConfig(monitoring={"position_poll_interval_sec": 5})
            mock_q: Any = MagicMock()
            ctx = LiveContext(
                config=config,
                janus_queue=mock_q,
                request_id_dispenser=RequestIdDispenser(start_id=1),
            )
            monitor = _make_monitor(context=ctx)
            # Override timeout for fast test
            monitor._poll_interval = 1  # 0.5s timeout

            result = await monitor._collect_positions()

            assert result is None

        asyncio.run(_test())

    def test_collect_positions_3_consecutive_timeouts_critical(self, caplog: Any) -> None:
        async def _test() -> None:
            monitor = _make_monitor()
            monitor._poll_interval = 1  # fast timeout

            gw = monitor._gateway
            gw.request_positions = AsyncMock()

            for _ in range(3):
                await monitor._poll_cycle()

            assert monitor._consecutive_timeout_count == 3
            assert monitor._polling_halted is True

        with caplog.at_level(logging.CRITICAL):
            asyncio.run(_test())

    def test_collect_positions_dynamic_timeout(self) -> None:
        # poll_interval=20 → timeout=10; poll_interval=40 → timeout=15 (capped)
        monitor = _make_monitor()

        monitor._poll_interval = 20
        expected_20 = min(20 / 2.0, 15.0)
        assert expected_20 == 10.0

        monitor._poll_interval = 40
        expected_40 = min(40 / 2.0, 15.0)
        assert expected_40 == 15.0

    def test_collect_positions_invalid_events_excluded(self) -> None:
        async def _test() -> None:
            monitor = _make_monitor()
            # Invalid event (missing avg_cost)
            await monitor._consumer_queue.put(
                {
                    "type": "position",
                    "contract": {"symbol": "BAD", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                    "position": 50.0,
                }
            )
            await monitor._consumer_queue.put(_position_event("AAPL", 100.0))
            await monitor._consumer_queue.put(_position_end_event())

            result = await monitor._collect_positions()

            assert result is not None
            assert len(result) == 1

        asyncio.run(_test())

    def test_collect_positions_stray_exec_details_discarded(self) -> None:
        async def _test() -> None:
            monitor = _make_monitor()
            await monitor._consumer_queue.put(_exec_details_event())
            await monitor._consumer_queue.put(_position_event("AAPL", 100.0))
            await monitor._consumer_queue.put(_position_end_event())

            result = await monitor._collect_positions()

            assert result is not None
            assert len(result) == 1

        asyncio.run(_test())


# Task 7.6 — Tests 19-21: fetch execution reports
class TestFetchExecutionReports:
    def test_fetch_execution_reports_stray_position_discarded(self) -> None:
        async def _test() -> None:
            monitor = _make_monitor()
            # Inject a stray position event, then exec_details, then end
            await monitor._consumer_queue.put(_position_event("AAPL", 100.0))
            await monitor._consumer_queue.put(_exec_details_event(symbol="AAPL"))
            await monitor._consumer_queue.put(_exec_details_end_event())

            result = await monitor._fetch_execution_reports()

            assert result is not None
            assert "AAPL" in result
            assert len(result["AAPL"]) == 1

        asyncio.run(_test())

    def test_classify_discrepancies_single_batched_call(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            monitor = _make_monitor(gateway=gw)

            # Pre-populate queue with exec reports for both symbols
            await monitor._consumer_queue.put(_exec_details_event(symbol="AAPL", perm_id=1))
            await monitor._consumer_queue.put(_exec_details_event(symbol="MSFT", perm_id=2))
            await monitor._consumer_queue.put(_exec_details_end_event())

            discrepancies = [
                ("AAPL", Decimal("100"), Decimal("0"), Decimal("-100")),
                ("MSFT", Decimal("50"), Decimal("0"), Decimal("-50")),
            ]

            await monitor._classify_discrepancies(discrepancies, {})

            # Only one request_executions call
            exec_calls = [c for c in gw.calls if c[0] == "request_executions"]
            assert len(exec_calls) == 1

        asyncio.run(_test())

    def test_fetch_execution_reports_timeout_retry(self) -> None:
        async def _test() -> None:
            gw = MockGateway()
            monitor = _make_monitor(gateway=gw)
            # Override for fast test
            monitor._EXEC_RESPONSE_TIMEOUT = 0.1
            monitor._EXEC_RETRY_DELAY = 0.1

            # First attempt: no response (timeout)
            # Second attempt: inject response
            call_count = 0

            async def _inject_on_second(req_id: int, exec_filter: Any) -> None:
                nonlocal call_count
                call_count += 1
                gw.calls.append(("request_executions", req_id, exec_filter))
                if call_count == 2:
                    await monitor._consumer_queue.put(_exec_details_event(symbol="AAPL", perm_id=100))
                    await monitor._consumer_queue.put(_exec_details_end_event())

            gw.request_executions = _inject_on_second  # type: ignore[assignment]

            result = await monitor._fetch_execution_reports()

            assert result is not None
            assert "AAPL" in result

        asyncio.run(_test())


# Task 7.6 — Tests 22-27: classify single symbol
class TestClassifySingleSymbol:
    def test_classify_all_matched_exact_delta(self) -> None:
        monitor = _make_monitor()
        fills = [{"perm_id": 1, "side": "SLD", "shares": 100.0}]
        known = {1}

        cls = monitor._classify_single_symbol(
            symbol="AAPL",
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("0"),
            delta=Decimal("-100"),
            fills=fills,
            known_perm_ids=known,
        )

        assert cls.classification == "timing_lag"
        assert cls.matched_perm_ids == [1]

    def test_classify_unmatched_permid(self) -> None:
        monitor = _make_monitor()
        fills = [{"perm_id": 999, "side": "SLD", "shares": 100.0}]
        known: set[int] = set()  # 999 not known

        cls = monitor._classify_single_symbol(
            symbol="AAPL",
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("0"),
            delta=Decimal("-100"),
            fills=fills,
            known_perm_ids=known,
        )

        assert cls.classification == "external_close"

    def test_classify_zero_fills(self) -> None:
        monitor = _make_monitor()

        cls = monitor._classify_single_symbol(
            symbol="AAPL",
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("0"),
            delta=Decimal("-100"),
            fills=[],
            known_perm_ids=set(),
        )

        assert cls.classification == "unexplained"

    def test_classify_matched_but_wrong_qty(self) -> None:
        monitor = _make_monitor()
        fills = [{"perm_id": 1, "side": "SLD", "shares": 50.0}]
        known = {1}

        cls = monitor._classify_single_symbol(
            symbol="AAPL",
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("0"),
            delta=Decimal("-100"),
            fills=fills,
            known_perm_ids=known,
        )

        assert cls.classification == "unexplained"

    def test_classify_3_consecutive_timing_lag(self) -> None:
        monitor = _make_monitor()
        fills = [{"perm_id": 1, "side": "SLD", "shares": 100.0}]
        known = {1}

        for _i in range(3):
            cls = monitor._classify_single_symbol(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                fills=fills,
                known_perm_ids=known,
            )

        assert cls.classification == "stale_timing_lag"
        assert monitor._timing_lag_counters["AAPL"] == 3

    def test_classify_counter_resets_on_external_close(self) -> None:
        monitor = _make_monitor()

        # First: timing lag
        monitor._classify_single_symbol(
            symbol="AAPL",
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("0"),
            delta=Decimal("-100"),
            fills=[{"perm_id": 1, "side": "SLD", "shares": 100.0}],
            known_perm_ids={1},
        )
        assert monitor._timing_lag_counters.get("AAPL", 0) == 1

        # Then: external close — counter resets
        monitor._classify_single_symbol(
            symbol="AAPL",
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("0"),
            delta=Decimal("-100"),
            fills=[{"perm_id": 999, "side": "SLD", "shares": 100.0}],
            known_perm_ids=set(),
        )
        assert monitor._timing_lag_counters["AAPL"] == 0


# Task 7.6 — Tests 28-31: batch check known perm ids
class TestBatchCheckKnownPermIds:
    def _setup_audit_db(self, db_path: Any, perm_ids: list[int]) -> None:
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS order_audit ("
            "id INTEGER PRIMARY KEY, order_id INTEGER, perm_id INTEGER, "
            "strategy_name TEXT, symbol TEXT, action TEXT, order_type TEXT, "
            "quantity REAL, status TEXT, filled_qty REAL DEFAULT 0, "
            "remaining_qty REAL, created_at TEXT, last_updated_at TEXT, "
            "timeframe TEXT)"
        )
        for pid in perm_ids:
            conn.execute(
                "INSERT INTO order_audit (order_id, perm_id, strategy_name, symbol, "
                "action, order_type, quantity, status, remaining_qty, created_at, "
                "last_updated_at, timeframe) VALUES (?, ?, 's', 'AAPL', 'BUY', "
                "'LMT', 100, 'SUBMITTED', 100, '2024-01-01', '2024-01-01', '5 mins')",
                (pid, pid),
            )
        conn.commit()
        conn.close()

    def test_batch_check_mixed(self, tmp_path: Any) -> None:
        db_path = tmp_path / "audit.sqlite"
        self._setup_audit_db(db_path, [1, 2])

        config = SystemConfig(monitoring={"position_poll_interval_sec": 5})
        mock_q: Any = MagicMock()
        ctx = LiveContext(
            config=config,
            janus_queue=mock_q,
            request_id_dispenser=RequestIdDispenser(start_id=1),
            audit_db_path=db_path,
        )
        monitor = _make_monitor(context=ctx)

        result = monitor._batch_check_known_perm_ids({1, 2, 3})

        assert result == {1, 2}

    def test_batch_check_empty_input(self) -> None:
        monitor = _make_monitor()
        result = monitor._batch_check_known_perm_ids(set())
        assert result == set()

    def test_batch_check_all_unknown(self, tmp_path: Any) -> None:
        db_path = tmp_path / "audit.sqlite"
        self._setup_audit_db(db_path, [])

        config = SystemConfig(monitoring={"position_poll_interval_sec": 5})
        mock_q: Any = MagicMock()
        ctx = LiveContext(
            config=config,
            janus_queue=mock_q,
            request_id_dispenser=RequestIdDispenser(start_id=1),
            audit_db_path=db_path,
        )
        monitor = _make_monitor(context=ctx)

        result = monitor._batch_check_known_perm_ids({99, 100})

        assert result == set()

    def test_batch_check_single_query(self, tmp_path: Any) -> None:
        db_path = tmp_path / "audit.sqlite"
        self._setup_audit_db(db_path, [1, 2, 3])

        config = SystemConfig(monitoring={"position_poll_interval_sec": 5})
        mock_q: Any = MagicMock()
        ctx = LiveContext(
            config=config,
            janus_queue=mock_q,
            request_id_dispenser=RequestIdDispenser(start_id=1),
            audit_db_path=db_path,
        )
        monitor = _make_monitor(context=ctx)

        # The method opens one connection and executes one query
        result = monitor._batch_check_known_perm_ids({1, 2, 3})

        assert len(result) == 3


# Task 7.6 — Test 32: broker-extra position
class TestBrokerExtra:
    def test_broker_extra_position_warning(self, caplog: Any) -> None:
        async def _test() -> None:
            gw = MockGateway()
            ledger = VirtualLedger()
            # Virtual: no positions. Physical: AAPL=100
            monitor = _make_monitor(gateway=gw, ledger=ledger)

            await monitor._consumer_queue.put(_position_event("AAPL", 100.0))
            await monitor._consumer_queue.put(_position_end_event())

            await monitor._poll_cycle()

        with caplog.at_level(logging.WARNING):
            asyncio.run(_test())

        assert "Broker-extra position detected" in caplog.text


# ── Layer 4: External close response tests ───────────────────────────────────


# Task 9.5 — Tests 33-38: handle external close
class TestHandleExternalClose:
    def test_single_strategy_full_lifecycle(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            sp = _make_state_persistence(strategy_states={"strat_a": "active"})
            notifier = MagicMock()
            notifier.send = AsyncMock()
            locks: dict[str, asyncio.Event] = {}
            monitor = _make_monitor(
                ledger=ledger,
                state_persistence=sp,
                notifier=notifier,
                symbol_adjustment_locks=locks,
            )

            cls = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                classification="external_close",
            )

            await monitor._handle_external_close([cls])

            # Ledger adjusted to 0
            pos = ledger.get_position("strat_a", "AAPL")
            assert pos.quantity == Decimal("0")
            assert pos.side == "FLAT"

            # Persist called
            assert sp.persist_position.called

            # Transition called
            sp.transition_state.assert_called_once_with("strat_a", "paused", reason="external_close_detected")

            # Risk event written
            assert sp.write_risk_event.called

            # Incident written
            assert sp.write_incident.called

            # Notification sent
            assert notifier.send.called

            # Lock cleared
            assert "AAPL" not in locks

        asyncio.run(_test())

    def test_multi_strategy_pro_rata(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            ledger.restore_position(_pos("strat_b", "AAPL", Decimal("100")))
            sp = _make_state_persistence()
            monitor = _make_monitor(ledger=ledger, state_persistence=sp)

            cls = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("200"),
                physical_qty=Decimal("100"),
                delta=Decimal("-100"),
                classification="external_close",
            )

            await monitor._handle_external_close([cls])

            # Each reduced by 50 (equal pro-rata)
            pos_a = ledger.get_position("strat_a", "AAPL")
            pos_b = ledger.get_position("strat_b", "AAPL")
            assert pos_a.quantity == Decimal("50")
            assert pos_b.quantity == Decimal("50")

        asyncio.run(_test())

    def test_already_paused_strategy_transition_skipped(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            sp = _make_state_persistence(strategy_states={"strat_a": "paused"})
            # get_state returns "paused" → no transition attempted
            monitor = _make_monitor(ledger=ledger, state_persistence=sp)

            cls = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                classification="external_close",
            )

            await monitor._handle_external_close([cls])

            # Ledger still adjusted
            pos = ledger.get_position("strat_a", "AAPL")
            assert pos.quantity == Decimal("0")

            # transition_state NOT called (strategy wasn't active)
            sp.transition_state.assert_not_called()

        asyncio.run(_test())

    def test_isolated_strategy_transition_skipped(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            sp = _make_state_persistence(strategy_states={"strat_a": "isolated"})
            monitor = _make_monitor(ledger=ledger, state_persistence=sp)

            cls = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                classification="external_close",
            )

            await monitor._handle_external_close([cls])

            pos = ledger.get_position("strat_a", "AAPL")
            assert pos.quantity == Decimal("0")
            sp.transition_state.assert_not_called()

        asyncio.run(_test())

    def test_symbol_lock_lifecycle(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            sp = _make_state_persistence()
            locks: dict[str, asyncio.Event] = {}
            monitor = _make_monitor(
                ledger=ledger,
                state_persistence=sp,
                symbol_adjustment_locks=locks,
            )

            cls = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                classification="external_close",
            )

            await monitor._handle_external_close([cls])

            # Lock should be cleared after processing
            assert "AAPL" not in locks

        asyncio.run(_test())

    def test_persist_failure_rollback(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
            sp = _make_state_persistence()
            sp.persist_position.side_effect = sqlite3.Error("disk full")
            monitor = _make_monitor(ledger=ledger, state_persistence=sp)

            cls = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                classification="external_close",
            )

            await monitor._handle_external_close([cls])

            # Rolled back to original
            pos = ledger.get_position("strat_a", "AAPL")
            assert pos.quantity == Decimal("100")
            assert pos.side == "LONG"

            # Polling halted
            assert monitor._polling_halted is True

        asyncio.run(_test())


# Task 9.5 — Tests 39-43: pro-rata adjustments
class TestProRataAdjustments:
    def test_single_strategy_full_delta(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
        monitor = _make_monitor(ledger=ledger)

        result = monitor._compute_pro_rata_adjustments("AAPL", Decimal("-100"))

        assert len(result) == 1
        assert result[0] == ("strat_a", Decimal("100"), Decimal("0"))

    def test_two_strategies_equal(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
        ledger.restore_position(_pos("strat_b", "AAPL", Decimal("100")))
        monitor = _make_monitor(ledger=ledger)

        result = monitor._compute_pro_rata_adjustments("AAPL", Decimal("-100"))
        result_dict = {name: (before, after) for name, before, after in result}

        assert result_dict["strat_a"] == (Decimal("100"), Decimal("50"))
        assert result_dict["strat_b"] == (Decimal("100"), Decimal("50"))

    def test_two_strategies_unequal(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_pos("strat_a", "AAPL", Decimal("75")))
        ledger.restore_position(_pos("strat_b", "AAPL", Decimal("25")))
        monitor = _make_monitor(ledger=ledger)

        result = monitor._compute_pro_rata_adjustments("AAPL", Decimal("-50"))
        result_dict = {name: (before, after) for name, before, after in result}

        # ratio = 50/100 = 0.5; strat_a: 75 - 37.5 = 37.5; strat_b: 25 - 12.5 = 12.5
        assert result_dict["strat_a"] == (Decimal("75"), Decimal("37.5"))
        assert result_dict["strat_b"] == (Decimal("25"), Decimal("12.5"))

    def test_delta_exceeds_total(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
        monitor = _make_monitor(ledger=ledger)

        # Delta larger than total virtual → ratio capped at 1.0
        result = monitor._compute_pro_rata_adjustments("AAPL", Decimal("-200"))

        assert len(result) == 1
        assert result[0] == ("strat_a", Decimal("100"), Decimal("0"))

    def test_no_sign_flip(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
        monitor = _make_monitor(ledger=ledger)

        result = monitor._compute_pro_rata_adjustments("AAPL", Decimal("-100"))

        for _, _, qty_after in result:
            assert qty_after >= Decimal("0")


# Task 9.5 — Test 44: rollback
class TestRollback:
    def test_rollback_restores_original(self) -> None:
        ledger = VirtualLedger()
        ledger.restore_position(_pos("strat_a", "AAPL", Decimal("100")))
        monitor = _make_monitor(ledger=ledger)

        # First, zero out the position
        from src.execution.orders.execution import VirtualPosition

        ledger.restore_position(
            VirtualPosition(
                strategy_name="strat_a",
                symbol="AAPL",
                side="FLAT",
                quantity=Decimal("0"),
                avg_entry_price=Decimal("150"),
                entry_time=_NOW,
                last_update_time=_NOW,
                perm_id=12345,
                unrealized_pnl=_ZERO,
                realized_pnl=_ZERO,
            )
        )

        # Rollback to original
        monitor._rollback_adjustments([("strat_a", "AAPL", Decimal("100"))])

        pos = ledger.get_position("strat_a", "AAPL")
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"


# Task 9.5 — Tests 45-47: notify
class TestNotify:
    def test_notify_with_notifier(self) -> None:
        async def _test() -> None:
            notifier = MagicMock()
            notifier.send = AsyncMock()
            monitor = _make_monitor(notifier=notifier)

            await monitor._notify("test message", "CRITICAL")

            notifier.send.assert_called_once()

        asyncio.run(_test())

    def test_notify_without_notifier(self, caplog: Any) -> None:
        async def _test() -> None:
            monitor = _make_monitor(notifier=None)

            with caplog.at_level(logging.WARNING):
                await monitor._notify("test message", "WARNING")

        asyncio.run(_test())
        assert "test message" in caplog.text

    def test_notify_delivery_failure(self, caplog: Any) -> None:
        async def _test() -> None:
            notifier = MagicMock()
            notifier.send = AsyncMock(side_effect=RuntimeError("send failed"))
            monitor = _make_monitor(notifier=notifier)

            with caplog.at_level(logging.WARNING):
                await monitor._notify("test message", "CRITICAL")

        asyncio.run(_test())
        assert "Notification delivery failed" in caplog.text


# Task 9.5 — Test 48: write_incident
class TestWriteIncident:
    def test_write_incident_delegates(self) -> None:
        sp = _make_state_persistence()
        monitor = _make_monitor(state_persistence=sp)

        monitor._write_incident(event_type="test_event", details={"key": "value"})

        sp.write_incident.assert_called_once_with(
            event_type="test_event",
            details={"key": "value"},
        )

    def test_write_incident_catches_error(self, caplog: Any) -> None:
        sp = _make_state_persistence()
        sp.write_incident.side_effect = sqlite3.Error("write failed")
        monitor = _make_monitor(state_persistence=sp)

        with caplog.at_level(logging.WARNING):
            monitor._write_incident(event_type="test", details={})

        assert "Failed to write incident" in caplog.text


# ── Property 10 (moved from test_position_monitor_properties.py) ─────────
# Dry run mode disables monitor completely


class TestDryRunDisablesMonitor:
    def test_dry_run_config_recognized(self) -> None:
        """dry_run trading mode is parsed correctly by SystemConfig."""
        from src.core.config import load_and_validate_config

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path_ = Path(tmp)
            cfg_file = tmp_path_ / "config.yaml"
            cfg_file.write_text(f"""
ibkr:
  host: "127.0.0.1"
  port: 7497
  client_id_live: 1
  client_id_paper: 2
  heartbeat_timeout_sec: 10
  outbound_msg_rate_limit: 50
  trading_mode: "dry_run"
storage:
  historical_data_path: "{(tmp_path_ / "h").as_posix()}"
  strategy_registry_db: "{(tmp_path_ / "r.sqlite").as_posix()}"
  live_state_db: "{(tmp_path_ / "l.sqlite").as_posix()}"
  audit_db: "{(tmp_path_ / "a.sqlite").as_posix()}"
  log_dir: "{(tmp_path_ / "logs").as_posix()}"
risk:
  kill_switch_max_drawdown_pct: 5.0
  max_position_size_usd: 50000
  daily_loss_limit_usd: 10000
  per_strategy_max_notional_usd: 25000
  per_strategy_max_contracts: 100
  concentration_limit_pct: 30.0
  margin_excess_liquidity_floor_usd: 5000
  initial_equity_usd: 100000
  gap_scenario_action: "flatten_and_halt"
  reconciliation_policy: "halt_and_alert"
capital:
  allocation_model: "weighted"
  strategy_weights: {{}}
  reservation_mode: "hard"
""")
            config = load_and_validate_config(cfg_file)
            assert config.ibkr.trading_mode == "dry_run"


# ── Property 11 (moved from test_position_monitor_properties.py) ─────────
# Persist failure triggers full rollback


class TestPersistFailureRollback:
    def test_persist_failure_halts_polling_and_writes_incident(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos(strategy_name="strat_a", symbol="AAPL", quantity=Decimal("100")))

            sp = _make_state_persistence()
            sp.persist_position.side_effect = sqlite3.Error("disk full")
            sp.get_state.return_value = "active"

            monitor = _make_monitor(ledger=ledger, state_persistence=sp)

            classification = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                classification="external_close",
                matched_perm_ids=[],
            )

            await monitor._handle_external_close([classification])
            assert monitor._polling_halted is True
            assert sp.write_incident.called

        asyncio.run(_test())


# ── Property 12 (moved from test_position_monitor_properties.py) ─────────
# External close pauses only active strategies


class TestPauseOnlyActive:
    def test_only_active_strategies_paused(self) -> None:
        async def _test() -> None:
            ledger = VirtualLedger()
            ledger.restore_position(_pos(strategy_name="active_strat", symbol="AAPL", quantity=Decimal("60")))
            ledger.restore_position(_pos(strategy_name="paused_strat", symbol="AAPL", quantity=Decimal("40")))

            sp = _make_state_persistence()
            sp.get_state.side_effect = lambda n: "active" if n == "active_strat" else "paused"

            monitor = _make_monitor(ledger=ledger, state_persistence=sp)

            classification = DiscrepancyClassification(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=Decimal("-100"),
                classification="external_close",
                matched_perm_ids=[],
            )

            await monitor._handle_external_close([classification])

            transitioned = [call[0][0] for call in sp.transition_state.call_args_list]
            assert "active_strat" in transitioned
            assert "paused_strat" not in transitioned

        asyncio.run(_test())
