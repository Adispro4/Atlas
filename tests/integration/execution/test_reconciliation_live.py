# Feature: boot-reconciliation
# Phase 4.6: Live TWS integration tests for BootReconciler
"""Live integration tests for BootReconciler against a real TWS connection.

Tests verify real round-trip behaviour of reqPositions, reqAllOpenOrders,
reqExecutions, and the full BootReconciler.run() sequence on a paper account.

Auto-skipped unless ``--run-tws`` is passed or ``TWS_HOST`` env var is set.

NOTE: The full reconciliation test uses ``auto_adopt`` policy so that
pre-existing positions in the paper account (from prior test runs or
manual trading) don't cause a FAILED result. The test verifies
PASSED or ADOPTED — both are valid outcomes.

Run with:
    pytest tests/integration/execution/test_reconciliation_live.py --run-tws -v --tb=short
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any

import pytest

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger
from src.execution.state.reconciliation import BootReconciler, ReconciliationResult
from src.execution.state.state import StatePersistence
from src.gateway.gateway import IBKRGateway
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


if TYPE_CHECKING:
    from pathlib import Path


# ── Helpers ───────────────────────────────────────────────────────────────────


def _load_config() -> SystemConfig:
    return load_and_validate_config(resolve_config_path(None))


def _build_infra(
    config: SystemConfig,
    tmp_path: Path,
) -> tuple[LiveContext, IBKRGateway, OrderIdDispenser, Any, AsyncTokenBucketRateLimiter]:
    import janus

    q: janus.Queue[dict] = janus.Queue()
    dispenser = RequestIdDispenser(start_id=70_000)
    oid = OrderIdDispenser(db_path=tmp_path / "oid.sqlite", start_id=1)
    rl = AsyncTokenBucketRateLimiter(
        capacity=config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(config.ibkr.outbound_msg_rate_limit),
    )
    ctx = LiveContext(
        config=config,
        janus_queue=q,
        request_id_dispenser=dispenser,
        order_id_dispenser=oid,
        rate_limiter=rl,
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )
    gw = IBKRGateway(ctx, rate_limiter=rl)
    return ctx, gw, oid, q, rl


async def _cancel_dispatcher(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


# ══════════════════════════════════════════════════════════════════════════════
# Test 1: reqPositions round-trip
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestReqPositionsRoundtrip:
    """Real reqPositions() -> collect -> verify response format."""

    def test_reqpositions_roundtrip(self, tmp_path: Path) -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_pos",
                    consumer_q,
                    frozenset({"position", "position_end"}),
                )

                await gw.request_positions()

                positions: list[dict[str, Any]] = []
                got_end = False
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "position":
                            positions.append(ev)
                        if ev.get("type") == "position_end":
                            got_end = True
                            break
                    except TimeoutError:
                        continue

                assert got_end, "position_end not received within 15s"

                for pos in positions:
                    contract = pos.get("contract")
                    assert isinstance(contract, dict)
                    assert "symbol" in contract
                    assert "secType" in contract
                    assert isinstance(pos.get("position"), int | float)
                    assert isinstance(pos.get("avg_cost"), int | float)

                print(f"  reqPositions: {len(positions)} positions reported")

                gw.deregister_consumer("test_pos")
                await _cancel_dispatcher(dispatcher_task)
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 2: reqAllOpenOrders round-trip
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestReqAllOpenOrdersRoundtrip:
    """Real reqAllOpenOrders() -> collect -> verify format."""

    def test_reqallopenorders_roundtrip(self, tmp_path: Path) -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_orders",
                    consumer_q,
                    frozenset({"open_order", "open_order_end", "order_status"}),
                )

                await gw.request_open_orders()

                open_orders: list[dict[str, Any]] = []
                got_end = False
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "open_order":
                            open_orders.append(ev)
                        elif ev.get("type") == "open_order_end":
                            got_end = True
                            break
                    except TimeoutError:
                        continue

                assert got_end, "open_order_end not received within 15s"

                for oo in open_orders:
                    assert isinstance(oo.get("order_id"), int)
                    assert isinstance(oo.get("contract"), dict)

                print(f"  reqAllOpenOrders: {len(open_orders)} open orders")

                gw.deregister_consumer("test_orders")
                await _cancel_dispatcher(dispatcher_task)
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 3: reqExecutions round-trip
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestReqExecutionsRoundtrip:
    """Real reqExecutions() -> collect -> verify format."""

    def test_reqexecutions_roundtrip(self, tmp_path: Path) -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_exec",
                    consumer_q,
                    frozenset({"exec_details", "exec_details_end", "commission_report"}),
                )

                from ibapi.execution import ExecutionFilter

                exec_filter = ExecutionFilter()
                exec_filter.time = ""
                req_id = ctx.request_id_dispenser.next()

                await gw.request_executions(req_id=req_id, exec_filter=exec_filter)

                exec_details: list[dict[str, Any]] = []
                got_end = False
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "exec_details":
                            exec_details.append(ev)
                        elif ev.get("type") == "exec_details_end":
                            got_end = True
                            break
                    except TimeoutError:
                        continue

                assert got_end, "exec_details_end not received within 15s"

                for ed in exec_details:
                    assert isinstance(ed.get("perm_id"), int)
                    assert isinstance(ed.get("shares"), int | float)
                    assert isinstance(ed.get("price"), int | float)

                print(f"  reqExecutions: {len(exec_details)} fills")

                gw.deregister_consumer("test_exec")
                await _cancel_dispatcher(dispatcher_task)
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 4: Full BootReconciler.run() on paper account
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestFullReconciliationPaperMode:
    """Connect paper, run full BootReconciler.run() and verify result.

    Uses auto_adopt policy so pre-existing positions in the paper account
    (from prior tests or manual trading) are adopted rather than causing
    a halt. Both PASSED (no positions) and ADOPTED (positions auto-adopted)
    are valid results.
    """

    def test_full_reconciliation_paper_mode(self, tmp_path: Path) -> None:
        # Force auto_adopt regardless of what config.yaml says
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        # Override the reconciliation policy to auto_adopt for this test
        # by constructing a new SystemConfig with the override
        config_dict = config.model_dump()
        config_dict["risk"]["reconciliation_policy"] = "auto_adopt"
        override_config = SystemConfig.model_validate(config_dict)

        # Rebuild context with the overridden config
        ctx_override = LiveContext(
            config=override_config,
            janus_queue=ctx.janus_queue,
            request_id_dispenser=ctx.request_id_dispenser,
            order_id_dispenser=ctx.order_id_dispenser,
            rate_limiter=ctx.rate_limiter,
            state_db_path=ctx.state_db_path,
            audit_db_path=ctx.audit_db_path,
        )

        async def _run() -> None:
            try:
                await gw.connect()
                oid.seed(gw._next_valid_order_id)
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                ledger = VirtualLedger()
                kill_switch = asyncio.Event()

                async with StatePersistence(ctx_override, ledger) as state_persistence:
                    loaded = state_persistence.rehydrate_positions(ledger)
                    print(f"  Rehydrated {loaded} positions from state DB")

                    from src.execution.orders.execution import ExecutionManager

                    em = ExecutionManager(
                        context=ctx_override,
                        gateway=gw,
                        kill_switch_event=kill_switch,
                        risk_gate=None,  # type: ignore[arg-type]
                        ledger=ledger,
                        state_persistence=state_persistence,
                    )
                    em.initialize_audit_db()

                    reconciler = BootReconciler(
                        context=ctx_override,
                        gateway=gw,
                        ledger=ledger,
                        state_persistence=state_persistence,
                        execution_manager=em,
                        kill_switch_event=kill_switch,
                        request_timeout_sec=30.0,
                    )

                    result = await reconciler.run()

                    assert result in (
                        ReconciliationResult.PASSED,
                        ReconciliationResult.ADOPTED,
                    ), f"Expected PASSED or ADOPTED, got {result}"

                    ss = state_persistence.get_session_state()
                    assert ss is not None
                    assert ss["phase"] == "operational"
                    assert "boot_reconciler" not in gw._consumers

                    all_pos = ledger.get_all_positions()
                    total = sum(len(v) for v in all_pos.values())
                    print(f"  Reconciliation result: {result.value}")
                    print(f"  Virtual ledger: {total} positions across {len(all_pos)} strategies")

                await _cancel_dispatcher(dispatcher_task)
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())
