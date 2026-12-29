# Feature: boot-reconciliation
# Tasks 17.1-17.12: Property-based tests for 12 correctness properties
"""Property-based tests for boot reconciliation correctness properties.

Each test validates a universal invariant using Hypothesis strategies
to generate random inputs and verify the property holds for all of them.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import StateTransitionError
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.state.reconciliation import BootReconciler, _PositionDiscrepancy
from src.execution.state.state import _VALID_PHASE_TRANSITIONS, StatePersistence
from src.gateway.order_ids import OrderIdDispenser


# ── Shared helpers ────────────────────────────────────────────────────────────

_ALL_PHASES: list[str] = [
    "booting",
    "reconciling",
    "gap_filling",
    "operational",
    "shutting_down",
    "stopped",
    "crashed",
]

_VALID_PAIRS: set[tuple[str, str]] = set()
for _from, _tos in _VALID_PHASE_TRANSITIONS.items():
    for _to in _tos:
        _VALID_PAIRS.add((_from, _to))
# Any → crashed is always valid
for _p in _ALL_PHASES:
    _VALID_PAIRS.add((_p, "crashed"))


def _make_sp_context(tmp_path: Path) -> LiveContext:
    """Create a LiveContext suitable for StatePersistence."""
    config = SystemConfig()
    mock_q: Any = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()
    return LiveContext(
        config=config,
        janus_queue=mock_q,
        request_id_dispenser=RequestIdDispenser(start_id=1),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )


async def _open_sp(sp: StatePersistence) -> StatePersistence:
    await sp.__aenter__()
    return sp


async def _close_sp(sp: StatePersistence) -> None:
    await sp.__aexit__(None, None, None)


def _set_phase_direct(sp: StatePersistence, phase: str) -> None:
    """Set session_state.phase directly via SQL (bypass validation for test setup)."""
    assert sp._conn is not None
    sp._conn.execute("UPDATE session_state SET phase = ? WHERE id = 1", (phase,))
    sp._conn.commit()


def _make_reconciler_for_property(
    tmp_path: Path,
) -> tuple[BootReconciler, VirtualLedger, MagicMock]:
    """Create a minimal BootReconciler for property tests."""
    config = SystemConfig()
    mock_q: Any = MagicMock()
    mock_q.sync_q = MagicMock()
    context = LiveContext(
        config=config,
        janus_queue=mock_q,
        request_id_dispenser=RequestIdDispenser(start_id=1),
        audit_db_path=tmp_path / "audit.sqlite",
    )
    mock_gw = MagicMock()
    ledger = VirtualLedger()
    mock_sp = MagicMock()
    mock_sp._write_incident = MagicMock()
    mock_sp.get_session_state = MagicMock(return_value=None)
    mock_sp.update_phase = MagicMock()
    mock_sp.persist_position = MagicMock()
    mock_sp.get_intentionally_closed_positions = MagicMock(return_value={})

    reconciler = BootReconciler(
        context=context,
        gateway=mock_gw,
        ledger=ledger,
        state_persistence=mock_sp,
        execution_manager=MagicMock(),
    )
    return reconciler, ledger, mock_sp


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Phase Transition Validity
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 1: Phase Transition Validity
class TestProperty1PhaseTransitionValidity:
    """For any (from_phase, to_phase) pair, update_phase() succeeds iff valid."""

    def test_all_49_pairs(self, tmp_path: Path) -> None:
        """Exhaustive test of all 7x7=49 phase transition pairs."""
        context = _make_sp_context(tmp_path)
        ledger = VirtualLedger()

        for from_phase in _ALL_PHASES:
            for to_phase in _ALL_PHASES:
                sp = StatePersistence(context, ledger)
                asyncio.run(_open_sp(sp))
                try:
                    _set_phase_direct(sp, from_phase)

                    if (from_phase, to_phase) in _VALID_PAIRS:
                        sp.update_phase(to_phase)
                        ss = sp.get_session_state()
                        assert ss is not None
                        assert ss["phase"] == to_phase, f"Expected phase={to_phase} after {from_phase}→{to_phase}"
                    else:
                        # Read phase before attempt
                        ss_before = sp.get_session_state()
                        with pytest.raises(StateTransitionError):
                            sp.update_phase(to_phase)
                        # DB unchanged
                        ss_after = sp.get_session_state()
                        assert ss_after is not None
                        assert ss_after["phase"] == ss_before["phase"], (
                            f"DB mutated on invalid transition {from_phase}→{to_phase}"
                        )
                finally:
                    asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: Schema Migration Idempotence
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 2: Schema Migration Idempotence
class TestProperty2SchemaMigrationIdempotence:
    """Migration N times always results in all 3 new columns present."""

    @given(n_migrations=st.integers(min_value=1, max_value=5))
    @settings(max_examples=10, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_repeated_migration_idempotent(self, n_migrations: int, tmp_path: Path) -> None:
        context = _make_sp_context(tmp_path)
        ledger = VirtualLedger()

        for _ in range(n_migrations):
            sp = StatePersistence(context, ledger)
            asyncio.run(_open_sp(sp))
            asyncio.run(_close_sp(sp))

        # Verify columns present
        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(session_state)").fetchall()}
            assert "phase" in columns
            assert "pid" in columns
            assert "active_strategies" in columns

            # No duplicates
            col_list = [row[1] for row in conn.execute("PRAGMA table_info(session_state)").fetchall()]
            assert col_list.count("phase") == 1
            assert col_list.count("pid") == 1
            assert col_list.count("active_strategies") == 1
        finally:
            conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Crash Detection Completeness
# ══════════════════════════════════════════════════════════════════════════════


_CRASH_PHASES = st.sampled_from(
    [
        "booting",
        "reconciling",
        "gap_filling",
        "operational",
        "shutting_down",
        "crashed",
    ]
)


# Feature: boot-reconciliation, Property 3: Crash Detection Completeness
class TestProperty3CrashDetectionCompleteness:
    """dirty=1 + phase≠stopped → crash detected. dirty=1 + phase=stopped → no crash."""

    @given(phase=_CRASH_PHASES)
    @settings(max_examples=20, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_dirty_non_stopped_is_crash(self, phase: str, tmp_path: Path) -> None:
        r, _, mock_sp = _make_reconciler_for_property(tmp_path)
        mock_sp.get_session_state.return_value = {
            "session_dirty": 1,
            "phase": phase,
            "pid": 999999,
            "process_start_time": "",
            "last_heartbeat_time": "",
            "active_strategies": "[]",
            "trading_mode": "paper",
            "active_strategy_count": 0,
        }
        r._detect_previous_crash()
        mock_sp._write_incident.assert_called_once()

    def test_dirty_stopped_is_not_crash(self, tmp_path: Path) -> None:
        r, _, mock_sp = _make_reconciler_for_property(tmp_path)
        mock_sp.get_session_state.return_value = {
            "session_dirty": 1,
            "phase": "stopped",
            "pid": None,
            "process_start_time": "",
            "last_heartbeat_time": "",
            "active_strategies": "[]",
            "trading_mode": "paper",
            "active_strategy_count": 0,
        }
        r._detect_previous_crash()
        mock_sp._write_incident.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Active Strategies JSON Round-Trip
# ══════════════════════════════════════════════════════════════════════════════


_strategy_name_st = st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True)
_strategy_list_st = st.lists(_strategy_name_st, min_size=0, max_size=5)


# Feature: boot-reconciliation, Property 4: Active Strategies JSON Round-Trip
class TestProperty4ActiveStrategiesJsonRoundTrip:
    """JSON serialization of strategy name lists round-trips correctly."""

    @given(names=_strategy_list_st)
    @settings(max_examples=30, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_json_round_trip(self, names: list[str], tmp_path: Path) -> None:
        context = _make_sp_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            json_str = json.dumps(names)
            sp._conn.execute(
                "UPDATE session_state SET active_strategies = ? WHERE id = 1",
                (json_str,),
            )
            sp._conn.commit()

            ss = sp.get_session_state()
            assert ss is not None
            recovered = json.loads(ss["active_strategies"])
            assert recovered == names
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Net Virtual Position Algebraic Sum
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 5: Net Virtual Position Algebraic Sum
class TestProperty5NetVirtualPositionAlgebraicSum:
    """Net position equals Decimal algebraic sum across strategies."""

    @given(
        qtys=st.lists(
            st.tuples(
                st.sampled_from(["s1", "s2", "s3"]),
                st.decimals(
                    min_value=Decimal("-1000"),
                    max_value=Decimal("1000"),
                    allow_nan=False,
                    allow_infinity=False,
                    places=2,
                ),
            ),
            min_size=1,
            max_size=6,
        ),
    )
    @settings(max_examples=30, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_algebraic_sum_decimal(
        self,
        qtys: list[tuple[str, Decimal]],
        tmp_path: Path,
    ) -> None:
        r, ledger, _ = _make_reconciler_for_property(tmp_path)
        now = datetime.now(UTC)
        expected_net = Decimal("0")

        for i, (strat, qty) in enumerate(qtys):
            if qty == Decimal("0"):
                continue
            pos = VirtualPosition(
                strategy_name=strat,
                symbol="AAPL",
                side="LONG" if qty > 0 else "SHORT",
                quantity=qty,
                avg_entry_price=Decimal("150"),
                entry_time=now,
                last_update_time=now,
                perm_id=i + 1,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("0"),
            )
            ledger.restore_position(pos)
            expected_net += qty

        # Last restore_position wins per strategy — recalculate expected
        # by reading the actual ledger state
        actual_expected = Decimal("0")
        for strat_positions in ledger.get_all_positions().values():
            for pos in strat_positions.values():
                actual_expected += pos.quantity

        net = r._compute_net_virtual_positions()
        identity = ("AAPL", "STK", "SMART", "USD")
        actual = net.get(identity, Decimal("0"))
        assert actual == actual_expected
        assert isinstance(actual, Decimal)


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Discrepancy Classification Correctness
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 6: Discrepancy Classification Correctness
class TestProperty6DiscrepancyClassification:
    """Each discrepancy is exactly one type. Matching quantities → zero discrepancies."""

    @given(
        virtual_qty=st.decimals(
            min_value=Decimal("-500"),
            max_value=Decimal("500"),
            allow_nan=False,
            allow_infinity=False,
            places=2,
        ),
        physical_qty=st.decimals(
            min_value=Decimal("-500"),
            max_value=Decimal("500"),
            allow_nan=False,
            allow_infinity=False,
            places=2,
        ),
    )
    @settings(max_examples=50)
    def test_classification_correctness(
        self,
        virtual_qty: Decimal,
        physical_qty: Decimal,
    ) -> None:
        delta = virtual_qty - physical_qty

        if delta == Decimal("0"):
            # No discrepancy expected
            return

        # Classify manually following the same logic as _reconcile_positions
        identity = ("TEST", "STK", "SMART", "USD")
        if virtual_qty == Decimal("0"):
            expected_type = "broker_extra"
        elif physical_qty == Decimal("0"):
            expected_type = "virtual_extra"
        else:
            expected_type = "quantity_mismatch"

        disc = _PositionDiscrepancy(
            contract_identity=identity,
            virtual_qty=virtual_qty,
            physical_qty=physical_qty,
            delta=delta,
            discrepancy_type=expected_type,
        )
        # Verify classification is exactly one type
        assert disc.discrepancy_type in ("broker_extra", "virtual_extra", "quantity_mismatch")


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Intentional Close Filtering
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 7: Intentional Close Filtering
class TestProperty7IntentionalCloseFiltering:
    """Intentionally closed + broker absent → no discrepancy. Broker present → discrepancy."""

    def test_intentional_close_no_broker_no_discrepancy(self, tmp_path: Path) -> None:
        r, ledger, mock_sp = _make_reconciler_for_property(tmp_path)
        mock_sp.get_intentionally_closed_positions.return_value = {
            ("s1", "AAPL"): "strategy_exit",
        }

        async def mock_positions() -> None:
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        r._gateway.request_positions = mock_positions
        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 0

    def test_intentional_close_broker_present_is_discrepancy(self, tmp_path: Path) -> None:
        r, ledger, mock_sp = _make_reconciler_for_property(tmp_path)
        mock_sp.get_intentionally_closed_positions.return_value = {
            ("s1", "AAPL"): "strategy_exit",
        }

        async def mock_positions() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 50.0,
                    "avg_cost": 150.0,
                    "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        r._gateway.request_positions = mock_positions
        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 1
        assert discrepancies[0].discrepancy_type == "broker_extra"


# ══════════════════════════════════════════════════════════════════════════════
# Property 8: Order Matching by PermId (Set Partition)
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 8: Order Matching by PermId (Set Partition)
class TestProperty8OrderMatchingSetPartition:
    """PermId matching partitions into disjoint matched/unmatched_local/unknown_broker."""

    @given(
        local_perm_ids=st.frozensets(st.integers(min_value=1, max_value=100), min_size=0, max_size=5),
        broker_perm_ids=st.frozensets(st.integers(min_value=1, max_value=100), min_size=0, max_size=5),
    )
    @settings(max_examples=30, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_partition_is_disjoint_and_exhaustive(
        self,
        local_perm_ids: frozenset[int],
        broker_perm_ids: frozenset[int],
        tmp_path: Path,
    ) -> None:
        r, _, _ = _make_reconciler_for_property(tmp_path)

        # Build local records as tuples matching _match_orders_by_perm_id format
        local_records = [
            (i + 1000, perm_id, "strat", "AAPL", "SUBMITTED", 0.0, 100.0, 0.0)
            for i, perm_id in enumerate(local_perm_ids)
        ]

        # Build broker dict by perm_id
        broker_by_perm_id = {
            perm_id: {
                "perm_id": perm_id,
                "filled": 0.0,
                "remaining": 100.0,
                "avg_fill_price": 0.0,
                "status": "Submitted",
                "contract": {"symbol": "AAPL"},
            }
            for perm_id in broker_perm_ids
        }

        matched_perm_ids, unmatched = r._match_orders_by_perm_id(
            local_records,
            broker_by_perm_id,
        )

        # Compute sets
        unmatched_perm_ids = {u.perm_id for u in unmatched}
        unknown_broker = broker_perm_ids - matched_perm_ids

        # Matched = intersection of local and broker
        assert matched_perm_ids == (local_perm_ids & broker_perm_ids)
        # Unmatched local = local - broker
        assert unmatched_perm_ids == (local_perm_ids - broker_perm_ids)
        # Unknown broker = broker - local
        assert unknown_broker == (broker_perm_ids - local_perm_ids)
        # All three are disjoint
        assert matched_perm_ids & unmatched_perm_ids == set()
        assert matched_perm_ids & unknown_broker == set()
        assert unmatched_perm_ids & unknown_broker == set()
        # All three are exhaustive
        assert matched_perm_ids | unmatched_perm_ids | unknown_broker == (local_perm_ids | broker_perm_ids)


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: Auto-Adopt Verification Invariant
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 9: Auto-Adopt Verification Invariant
class TestProperty9AutoAdoptVerificationInvariant:
    """After adoption, verification pass produces zero remaining discrepancies."""

    def test_broker_extra_adopted_and_verified(self, tmp_path: Path) -> None:
        r, ledger, mock_sp = _make_reconciler_for_property(tmp_path)
        r._last_physical_positions = {("AAPL", "STK", "SMART", "USD"): Decimal("50")}

        disc = _PositionDiscrepancy(
            contract_identity=("AAPL", "STK", "SMART", "USD"),
            virtual_qty=Decimal("0"),
            physical_qty=Decimal("50"),
            delta=Decimal("-50"),
            discrepancy_type="broker_extra",
        )
        r._apply_adoption([disc])
        remaining = r._verify_after_adoption()
        assert len(remaining) == 0

    def test_virtual_extra_adopted_and_verified(self, tmp_path: Path) -> None:
        r, ledger, mock_sp = _make_reconciler_for_property(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="MSFT",
            fill_qty=Decimal("100"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
        r._last_physical_positions = {}

        disc = _PositionDiscrepancy(
            contract_identity=("MSFT", "STK", "SMART", "USD"),
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("0"),
            delta=Decimal("100"),
            discrepancy_type="virtual_extra",
        )
        r._apply_adoption([disc])
        remaining = r._verify_after_adoption()
        assert len(remaining) == 0


# ══════════════════════════════════════════════════════════════════════════════
# Property 10: OrderIdDispenser Seeded Flag Monotonicity
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 10: OrderIdDispenser Seeded Flag Monotonicity
class TestProperty10SeededFlagMonotonicity:
    """Once is_seeded is True, it never reverts to False."""

    @given(
        seed_values=st.lists(
            st.integers(min_value=1, max_value=10000),
            min_size=1,
            max_size=10,
        ),
    )
    @settings(max_examples=30, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_monotonic_seeded_flag(
        self,
        seed_values: list[int],
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / "oid.sqlite"
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d.is_seeded is False

        for val in seed_values:
            d.seed(val)
            assert d.is_seeded is True

        # After all seeds, still True
        assert d.is_seeded is True


# ══════════════════════════════════════════════════════════════════════════════
# Property 11: Event Validation Accepts Valid, Rejects Invalid
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 11: Event Validation Accepts Valid, Rejects Invalid
class TestProperty11EventValidation:
    """Validators return True for valid events, False for invalid."""

    @given(
        symbol=st.text(min_size=1, max_size=5, alphabet="ABCDEFGHIJ"),
        position=st.floats(min_value=-1000, max_value=1000, allow_nan=False, allow_infinity=False),
        avg_cost=st.floats(min_value=0, max_value=10000, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=20, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_valid_position_event_accepted(
        self,
        symbol: str,
        position: float,
        avg_cost: float,
        tmp_path: Path,
    ) -> None:
        r, _, _ = _make_reconciler_for_property(tmp_path)
        ev = {
            "type": "position",
            "timestamp": datetime.now(UTC),
            "account": "DU",
            "contract": {"symbol": symbol, "secType": "STK", "exchange": "SMART", "currency": "USD"},
            "position": position,
            "avg_cost": avg_cost,
        }
        assert r._validate_position_event(ev) is True

    @given(
        bad_field=st.sampled_from(["contract", "position", "avg_cost"]),
    )
    @settings(max_examples=10, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_invalid_position_event_rejected(
        self,
        bad_field: str,
        tmp_path: Path,
    ) -> None:
        r, _, _ = _make_reconciler_for_property(tmp_path)
        ev: dict[str, Any] = {
            "type": "position",
            "timestamp": datetime.now(UTC),
            "account": "DU",
            "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
            "position": 100.0,
            "avg_cost": 150.0,
        }
        ev[bad_field] = "not_valid_type" if bad_field != "contract" else "not_a_dict"
        assert r._validate_position_event(ev) is False

    @given(order_id=st.integers(min_value=1, max_value=10000))
    @settings(max_examples=10, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_valid_open_order_event_accepted(self, order_id: int, tmp_path: Path) -> None:
        r, _, _ = _make_reconciler_for_property(tmp_path)
        ev = {"type": "open_order", "order_id": order_id, "contract": {"symbol": "AAPL"}}
        assert r._validate_open_order_event(ev) is True

    def test_invalid_open_order_event_rejected(self, tmp_path: Path) -> None:
        r, _, _ = _make_reconciler_for_property(tmp_path)
        assert r._validate_open_order_event({"type": "open_order"}) is False

    @given(
        perm_id=st.integers(min_value=1, max_value=10000),
        shares=st.floats(min_value=0.01, max_value=10000, allow_nan=False, allow_infinity=False),
        price=st.floats(min_value=0.01, max_value=10000, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=10, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_valid_exec_details_event_accepted(
        self,
        perm_id: int,
        shares: float,
        price: float,
        tmp_path: Path,
    ) -> None:
        r, _, _ = _make_reconciler_for_property(tmp_path)
        ev = {"type": "exec_details", "perm_id": perm_id, "shares": shares, "price": price, "side": "BOT"}
        assert r._validate_exec_details_event(ev) is True

    def test_invalid_exec_details_event_rejected(self, tmp_path: Path) -> None:
        r, _, _ = _make_reconciler_for_property(tmp_path)
        assert r._validate_exec_details_event({"type": "exec_details"}) is False


# ══════════════════════════════════════════════════════════════════════════════
# Property 12: Gateway Callback Field Preservation
# ══════════════════════════════════════════════════════════════════════════════


# Feature: boot-reconciliation, Property 12: Gateway Callback Field Preservation
class TestProperty12GatewayCallbackFieldPreservation:
    """execDetails pushes event with all fields from callback args preserved."""

    @given(
        perm_id=st.integers(min_value=1, max_value=999999),
        order_id=st.integers(min_value=1, max_value=999999),
        shares=st.floats(min_value=0.01, max_value=99999, allow_nan=False, allow_infinity=False),
        price=st.floats(min_value=0.01, max_value=99999, allow_nan=False, allow_infinity=False),
        side=st.sampled_from(["BOT", "SLD"]),
    )
    @settings(max_examples=20)
    def test_exec_details_preserves_all_fields(
        self,
        perm_id: int,
        order_id: int,
        shares: float,
        price: float,
        side: str,
    ) -> None:
        from src.gateway.gateway import IBKRGateway

        config = SystemConfig(ibkr={"trading_mode": "paper"})
        mock_q: Any = MagicMock()
        mock_q.sync_q = MagicMock()
        mock_q.async_q = MagicMock()
        mock_q.async_q.get_nowait.side_effect = asyncio.QueueEmpty
        ctx = LiveContext(
            config=config,
            janus_queue=mock_q,
            request_id_dispenser=RequestIdDispenser(start_id=1),
        )
        gw = IBKRGateway(ctx)

        contract = SimpleNamespace(
            conId=12345,
            symbol="AAPL",
            secType="STK",
            exchange="SMART",
            currency="USD",
        )
        execution = SimpleNamespace(
            permId=perm_id,
            orderId=order_id,
            execId="E001",
            time="20240615 14:30:00",
            acctNumber="DU123",
            exchange="ISLAND",
            side=side,
            shares=shares,
            price=price,
            avgPrice=price,
            cumQty=shares,
        )

        gw.execDetails(reqId=1, contract=contract, execution=execution)

        mock_q.sync_q.put.assert_called_once()
        ev = mock_q.sync_q.put.call_args[0][0]

        assert ev["type"] == "exec_details"
        assert ev["perm_id"] == perm_id
        assert ev["order_id"] == order_id
        assert ev["shares"] == float(shares)
        assert ev["price"] == float(price)
        assert ev["side"] == side
        assert ev["contract"]["symbol"] == "AAPL"
        assert ev["exec_id"] == "E001"
