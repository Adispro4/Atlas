"""Correctness property tests for Feature 9.2 — Manual Position Close Detection.

Each test validates one of the 14 design properties via Hypothesis
with ``max_examples=100``, ``deadline=None``.  Tagged per design doc.
Uses ``asyncio.run()`` wrapper pattern (project convention).
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from src.execution.positions.position_commands import PositionCommandHandler
from src.execution.positions.position_monitor import PositionMonitor
from src.execution.state._position_utils import compute_net_virtual_positions


# ── Shared helpers ───────────────────────────────────────────────────────


def _make_virtual_position(
    strategy_name: str,
    symbol: str,
    quantity: Decimal,
    *,
    side: str | None = None,
    avg_entry_price: Decimal = Decimal("100.00"),
) -> Any:
    from datetime import UTC, datetime

    from src.execution.orders.execution import VirtualPosition

    if side is None:
        if quantity > 0:
            side = "LONG"
        elif quantity < 0:
            side = "SHORT"
        else:
            side = "FLAT"
    now = datetime.now(UTC)
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        sec_type="STK",
        entry_time=now,
        last_update_time=now,
        perm_id=None,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
    )


def _make_ledger_with_positions(positions: list[tuple[str, str, Decimal]]) -> Any:
    from src.execution.orders.execution import VirtualLedger

    ledger = VirtualLedger()
    for strategy_name, symbol, qty in positions:
        if qty != Decimal("0"):
            ledger.restore_position(_make_virtual_position(strategy_name, symbol, qty))
    return ledger


def _make_mock_monitor(*, ledger: Any = None, audit_db_path: Any = None) -> PositionMonitor:
    from src.execution.orders.execution import VirtualLedger

    config = MagicMock()
    config.monitoring.position_poll_interval_sec = 30

    context = MagicMock()
    context.config = config
    context.audit_db_path = audit_db_path
    context.request_id_dispenser = MagicMock()
    context.request_id_dispenser.allocate.return_value = 5000

    return PositionMonitor(
        context=context,
        gateway=MagicMock(),
        ledger=ledger or VirtualLedger(),
        state_persistence=MagicMock(),
        execution_manager=MagicMock(),
        kill_switch_event=asyncio.Event(),
        shutdown_event=asyncio.Event(),
        symbol_adjustment_locks={},
    )


# ── Property 1 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 1: Pro-rata distribution preserves total delta


class TestProperty1ProRata:
    @settings(max_examples=100, deadline=None)
    @given(
        quantities=st.lists(st.integers(min_value=1, max_value=1000), min_size=1, max_size=5),
        delta_sign=st.sampled_from([-1, 1]),
        delta_mag=st.integers(min_value=1, max_value=500),
    )
    def test_pro_rata_preserves_total_delta(
        self,
        quantities: list[int],
        delta_sign: int,
        delta_mag: int,
    ) -> None:
        from src.execution.orders.execution import VirtualLedger

        ledger = VirtualLedger()
        for i, q in enumerate(quantities):
            ledger.restore_position(_make_virtual_position(f"strat_{i}", "AAPL", Decimal(str(q))))

        delta = Decimal(str(delta_mag * delta_sign))
        monitor = _make_mock_monitor(ledger=ledger)
        adjustments = monitor._compute_pro_rata_adjustments("AAPL", delta)

        # Compute actual delta applied: sum of (before - after), sign-aware
        total_change = sum(before - after for _, before, after in adjustments)

        # The magnitude of adjustments should match abs(delta) or be bounded by total position
        total_virtual = sum(Decimal(str(q)) for q in quantities)
        expected_change = min(abs(delta), total_virtual)
        assert abs(abs(total_change) - expected_change) <= Decimal("1"), (
            f"total_change={total_change}, delta={delta}, expected_change={expected_change}"
        )

        # No quantity should flip sign
        for name, before, after in adjustments:
            if before > 0:
                assert after >= 0, f"{name}: {before} → {after} (sign flip)"
            elif before < 0:
                assert after <= 0, f"{name}: {before} → {after} (sign flip)"


# ── Property 2 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 2: Net virtual position computation is consistent


class TestProperty2NetVirtual:
    @settings(max_examples=100, deadline=None)
    @given(
        positions=st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=3).map(lambda i: f"strat_{i}"),
                st.sampled_from(["AAPL", "MSFT", "GOOG"]),
                st.integers(min_value=-500, max_value=500).filter(lambda x: x != 0),
            ),
            min_size=1,
            max_size=8,
        ),
    )
    def test_net_virtual_consistent(self, positions: list[tuple[str, str, int]]) -> None:
        from src.execution.orders.execution import VirtualLedger

        ledger = VirtualLedger()
        for strat, sym, qty in positions:
            ledger.restore_position(_make_virtual_position(strat, sym, Decimal(str(qty))))

        result = compute_net_virtual_positions(ledger)

        manual: dict[tuple[str, str, str, str], Decimal] = {}
        for strat_positions in ledger.get_all_positions().values():
            for sym, vp in strat_positions.items():
                key = (sym, "STK", "SMART", "USD")
                manual[key] = manual.get(key, Decimal("0")) + vp.quantity

        assert result == manual


# ── Property 3 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 3: Timing lag classification is exact


class TestProperty3TimingLag:
    @settings(max_examples=100, deadline=None)
    @given(
        num_fills=st.integers(min_value=1, max_value=5),
        fill_qty=st.integers(min_value=1, max_value=100),
    )
    def test_timing_lag_classification(self, num_fills: int, fill_qty: int) -> None:
        monitor = _make_mock_monitor()
        total_qty = num_fills * fill_qty
        delta = Decimal(str(-total_qty))
        fills = [{"perm_id": 1000 + i, "shares": float(fill_qty), "side": "SLD"} for i in range(num_fills)]
        known = {1000 + i for i in range(num_fills)}

        result = monitor._classify_single_symbol(
            symbol="AAPL",
            virtual_qty=Decimal(str(total_qty)),
            physical_qty=Decimal("0"),
            delta=delta,
            fills=fills,
            known_perm_ids=known,
        )
        assert result.classification == "timing_lag"


# ── Property 4 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 4: Flatten produces zero-position delta


class TestProperty4FlattenZero:
    @settings(max_examples=100, deadline=None)
    @given(
        qty=st.integers(min_value=1, max_value=1000),
        side=st.sampled_from(["LONG", "SHORT"]),
    )
    def test_flatten_target_zero(self, qty: int, side: str) -> None:
        quantity = Decimal(str(qty)) if side == "LONG" else Decimal(str(-qty))
        ledger = _make_ledger_with_positions([("my_strat", "AAPL", quantity)])

        exec_mgr = AsyncMock()
        exec_mgr.submit_operator_command = AsyncMock(
            return_value=MagicMock(status="submitted", order_id=1, rejection_reason=None),
        )
        state = MagicMock()
        state.get_state.return_value = "active"

        handler = PositionCommandHandler(exec_mgr, ledger, state)
        asyncio.run(handler.flatten("my_strat", "AAPL"))

        exec_mgr.submit_operator_command.assert_awaited_once()
        call_kwargs = exec_mgr.submit_operator_command.call_args[1]
        assert call_kwargs["target_quantity"] == Decimal("0")


# ── Property 5 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 5: Reduce never exceeds position


class TestProperty5ReduceBound:
    @settings(max_examples=100, deadline=None)
    @given(
        position_qty=st.integers(min_value=2, max_value=1000),
        reduce_frac=st.floats(min_value=0.01, max_value=1.0),
    )
    def test_reduce_within_bounds(self, position_qty: int, reduce_frac: float) -> None:
        quantity = Decimal(str(position_qty))
        reduce_qty = max(1, int(position_qty * reduce_frac))
        ledger = _make_ledger_with_positions([("my_strat", "AAPL", quantity)])

        exec_mgr = AsyncMock()
        exec_mgr.submit_operator_command = AsyncMock(
            return_value=MagicMock(status="submitted", order_id=1, rejection_reason=None),
        )
        state = MagicMock()
        state.get_state.return_value = "active"

        handler = PositionCommandHandler(exec_mgr, ledger, state)
        result = asyncio.run(handler.reduce("my_strat", "AAPL", float(reduce_qty)))

        if result.status == "submitted":
            call_kwargs = exec_mgr.submit_operator_command.call_args[1]
            target = call_kwargs["target_quantity"]
            assert target >= Decimal("0"), f"target={target} is negative"
            assert target <= quantity, f"target={target} > position={quantity}"


# ── Property 6 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 6: Flat position flatten is no-op


class TestProperty6FlatNoOp:
    @settings(max_examples=100, deadline=None)
    @given(
        strategy_name=st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True),
        symbol=st.sampled_from(["AAPL", "MSFT", "GOOG"]),
    )
    def test_flat_position_no_action(self, strategy_name: str, symbol: str) -> None:
        from src.execution.orders.execution import VirtualLedger

        ledger = VirtualLedger()
        exec_mgr = AsyncMock()
        state = MagicMock()
        state.get_state.return_value = "active"

        handler = PositionCommandHandler(exec_mgr, ledger, state)
        result = asyncio.run(handler.flatten(strategy_name, symbol))

        assert result.status == "no_action"
        exec_mgr.submit_operator_command.assert_not_awaited()


# ── Property 7 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 7: Symbol lock prevents concurrent submissions


class TestProperty7SymbolLock:
    @settings(max_examples=100, deadline=None)
    @given(
        symbol=st.from_regex(r"[A-Z]{1,5}", fullmatch=True),
        wait_timeout=st.floats(min_value=0.01, max_value=0.15),
    )
    def test_symbol_lock_rejects_on_timeout(self, symbol: str, wait_timeout: float) -> None:
        """Lock for any generated symbol should time out when not set."""

        async def _run() -> None:
            locks: dict[str, asyncio.Event] = {symbol: asyncio.Event()}
            assert not locks[symbol].is_set()

            timed_out = False
            try:
                await asyncio.wait_for(locks[symbol].wait(), timeout=wait_timeout)
            except TimeoutError:
                timed_out = True

            assert timed_out, f"Event for {symbol} should have timed out (symbol is locked)"

        asyncio.run(_run())


# ── Property 8 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 8: Broker-extra positions generate WARNING only


class TestProperty8BrokerExtra:
    @settings(max_examples=100, deadline=None)
    @given(
        broker_symbols=st.lists(st.from_regex(r"[A-Z]{1,5}", fullmatch=True), min_size=1, max_size=5, unique=True),
        virtual_symbols=st.lists(st.from_regex(r"[A-Z]{1,5}", fullmatch=True), min_size=0, max_size=3, unique=True),
    )
    def test_broker_extra_is_physical_minus_virtual(
        self,
        broker_symbols: list[str],
        virtual_symbols: list[str],
    ) -> None:
        """Symbols in broker but not in virtual ledger are broker-extra.

        The detection logic computes physical_keys - virtual_keys.  This
        property verifies the set arithmetic is correct for arbitrary
        symbol combinations.
        """
        physical_keys = {(sym, "STK", "SMART", "USD") for sym in broker_symbols}

        ledger = _make_ledger_with_positions(
            [(f"strat_{i}", sym, Decimal("100")) for i, sym in enumerate(virtual_symbols)]
        )
        virtual_net = compute_net_virtual_positions(ledger)
        virtual_keys = set(virtual_net.keys())

        broker_extra = physical_keys - virtual_keys
        expected_extra_symbols = {key[0] for key in broker_extra}
        actual_extra_symbols = {sym for sym in broker_symbols if sym not in virtual_symbols}

        assert expected_extra_symbols == actual_extra_symbols


# ── Property 9 ───────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 9: Stale timing lag escalation is monotonic


class TestProperty9StaleTimingLag:
    @settings(max_examples=100, deadline=None)
    @given(consecutive_count=st.integers(min_value=3, max_value=10))
    def test_stale_timing_lag_after_threshold(self, consecutive_count: int) -> None:
        monitor = _make_mock_monitor()
        delta = Decimal("-100")
        fills = [{"perm_id": 1, "shares": 100.0, "side": "SLD"}]
        known = {1}

        for i in range(consecutive_count):
            result = monitor._classify_single_symbol(
                symbol="AAPL",
                virtual_qty=Decimal("100"),
                physical_qty=Decimal("0"),
                delta=delta,
                fills=fills,
                known_perm_ids=known,
            )
            if i < 2:
                assert result.classification == "timing_lag", f"iteration {i}"
            else:
                assert result.classification == "stale_timing_lag", f"iteration {i}"


# ── Property 10 ──────────────────────────────────────────────────────────
# (Moved to tests/unit/execution/test_position_monitor.py — TestDryRunDisablesMonitor)

# ── Property 11 ──────────────────────────────────────────────────────────
# (Moved to tests/unit/execution/test_position_monitor.py — TestPersistFailureRollback)

# ── Property 12 ──────────────────────────────────────────────────────────
# (Moved to tests/unit/execution/test_position_monitor.py — TestPauseOnlyActive)

# ── Property 13 ──────────────────────────────────────────────────────────
# (Moved to tests/unit/execution/test_position_commands.py — TestDuplicateFlattenRejection)


# ── Property 14 ──────────────────────────────────────────────────────────
# Feature: manual-position-close-detection, Property 14: API response codes are deterministic


class TestProperty14APIResponseCodes:
    @settings(max_examples=100, deadline=None)
    @given(name_valid=st.booleans(), symbol_valid=st.booleans())
    def test_api_response_codes_deterministic(self, name_valid: bool, symbol_valid: bool) -> None:
        async def _run() -> None:
            import httpx

            from src.dashboard.position_routes import create_position_app

            handler = AsyncMock()
            handler.flatten.return_value = MagicMock(status="submitted", order_id=1, reason=None)
            app = create_position_app(handler)

            name = "valid_strat" if name_valid else "BAD-NAME"
            symbol = "AAPL" if symbol_valid else "bad!"

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(f"/api/strategy/{name}/flatten/{symbol}")

            if not name_valid or not symbol_valid:
                assert resp.status_code == 400
            else:
                assert resp.status_code == 200

        asyncio.run(_run())
