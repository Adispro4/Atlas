"""Order queries, the version 2 database and the order ID limit."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.const import FIRST_LIVE_REQUEST_ID
from src.execution.orders.execution import VirtualLedger
from src.execution.state.state import CURRENT_SCHEMA_VERSION, StatePersistence, _migrate_v0_to_v1
from src.gateway.order_ids import OrderIdDispenser
from tests.unit.execution.state.test_state_integration import _make_context, _make_em_with_persistence


def _add_order(db: Path, order_id: int, *, parent_id: int | None, status: str = "SUBMITTED") -> None:
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO order_audit (order_id, strategy_name, symbol, action, order_type, quantity, status, "
        "remaining_qty, parent_id, timeframe, rebalance_id, created_at, last_updated_at) "
        "VALUES (?, 's', 'AAPL', 'BUY', 'LMT', 1, ?, 1, ?, '1 day', 'cycle', "
        "'2026-12-29T14:00:00+00:00', '2026-12-29T14:00:00+00:00')",
        (order_id, status, parent_id),
    )
    conn.commit()
    conn.close()


def test_order_queries_read_the_audit_database(tmp_path: Path) -> None:
    async def run() -> None:
        context = _make_context(tmp_path)
        async with StatePersistence(context, VirtualLedger()) as state:
            _make_em_with_persistence(context, state)
            audit = tmp_path / "audit.sqlite"
            _add_order(audit, 1, parent_id=0)
            _add_order(audit, 2, parent_id=1)
            _add_order(audit, 3, parent_id=None, status="PARTIAL_FILL")
            _add_order(audit, 4, parent_id=0, status="FILLED")

            assert state.get_cancellable_order_ids() == [1, 3]
            assert state.has_rebalance_for_date("s", "2026-12-29")
            assert not state.has_rebalance_for_date("s", "2026-12-28")

            state.update_order_status_on_cancel(1, rejection_reason="graceful_pause")
            assert state.get_cancellable_order_ids() == [3]

    asyncio.run(run())


def _write_version_1_database(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    _migrate_v0_to_v1(conn)
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL)")
    conn.execute("INSERT INTO schema_version VALUES (1, '2026-12-01T00:00:00+00:00')")
    conn.execute("CREATE TABLE rebalance_cycles (rebalance_id TEXT PRIMARY KEY)")
    conn.execute(
        "INSERT INTO session_state (id, session_dirty, process_start_time, last_heartbeat_time, trading_mode, "
        "high_water_mark_equity) VALUES (1, 0, 'x', 'x', 'paper', '106001')"
    )
    conn.execute(
        "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id) "
        "VALUES ('s', 'AAPL', '2026-12-01T15:00:00+00:00', 'BUY', 5, 100, 1)"
    )
    conn.commit()
    conn.close()


def test_version_1_database_is_copied_and_migrated(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def run() -> None:
        context = _make_context(tmp_path)
        assert context.state_db_path is not None
        _write_version_1_database(context.state_db_path)
        async with StatePersistence(context, VirtualLedger()) as state:
            assert state.load_hwm() is None
            assert len(state.get_trades("s")) == 1
            assert state.get_connection().execute("SELECT MAX(version) FROM schema_version").fetchone() == (
                CURRENT_SCHEMA_VERSION,
            )
            tables = {name for (name,) in state.get_connection().execute("SELECT name FROM sqlite_master")}
            assert "rebalance_cycles" not in tables

    asyncio.run(run())
    assert "Cleared the stored equity peak 106001" in caplog.text
    (copy,) = tmp_path.glob("live_state.v1-*.sqlite")
    conn = sqlite3.connect(str(copy))
    assert conn.execute("SELECT high_water_mark_equity FROM session_state").fetchone() == ("106001",)
    conn.close()


def _fill(ledger: VirtualLedger, state: StatePersistence, shares: int, price: str) -> None:
    position = ledger.on_fill(
        strategy_name="s",
        symbol="AAPL",
        fill_qty=Decimal(shares),
        fill_price=Decimal(price),
        perm_id=1,
        timestamp=datetime.now(UTC),
    )
    side = "BUY" if shares > 0 else "SELL"
    state.persist_fill(
        position,
        trade_time=datetime.now(UTC),
        side=side,
        fill_qty=Decimal(abs(shares)),
        fill_price=Decimal(price),
        perm_id=1,
        exit_reason="signal" if shares < 0 else None,
    )


@given(
    fills=st.lists(
        st.tuples(st.integers(-40, 40).filter(bool), st.decimals("1", "500", places=2)), min_size=1, max_size=12
    ),
    restart_after=st.integers(0, 12),
)
@settings(max_examples=40, deadline=None)
def test_a_restart_changes_neither_average_price_nor_profit(
    tmp_path_factory: pytest.TempPathFactory, fills: list[tuple[int, Decimal]], restart_after: int
) -> None:
    folder = tmp_path_factory.mktemp("state")

    async def run() -> None:
        steady, ledger = VirtualLedger(), VirtualLedger()
        for part in (fills[:restart_after], fills[restart_after:]):
            async with StatePersistence(_make_context(folder), ledger) as state:
                for shares, price in part:
                    _fill(ledger, state, shares, str(price))
                ledger = VirtualLedger()
                state.rehydrate_positions(ledger)
        async with StatePersistence(_make_context(folder), VirtualLedger()):
            for shares, price in fills:
                steady.on_fill(
                    strategy_name="s",
                    symbol="AAPL",
                    fill_qty=Decimal(shares),
                    fill_price=price,
                    perm_id=1,
                    timestamp=datetime.now(UTC),
                )
        restarted, expected = ledger.get_position("s", "AAPL"), steady.get_position("s", "AAPL")
        assert restarted.quantity == expected.quantity
        assert float(restarted.avg_entry_price) == pytest.approx(float(expected.avg_entry_price))
        assert float(restarted.realized_pnl) == pytest.approx(float(expected.realized_pnl))

    asyncio.run(run())


def test_a_position_that_its_trades_do_not_explain_keeps_its_average(tmp_path: Path) -> None:
    async def run() -> None:
        ledger = VirtualLedger()
        async with StatePersistence(_make_context(tmp_path), ledger) as state:
            _fill(ledger, state, 10, "100")
            _fill(ledger, state, 10, "120")
            changed = replace(ledger.get_position("s", "AAPL"), quantity=Decimal(15))
            state.persist_position(changed)
            ledger.restore_position(changed)
        after = VirtualLedger()
        async with StatePersistence(_make_context(tmp_path), after) as state:
            state.rehydrate_positions(after)
            _fill(after, state, -10, "130")
            assert after.get_position("s", "AAPL").avg_entry_price == Decimal(110)
            query = "SELECT exit_reason FROM strategy_trades ORDER BY id"
            assert state.get_connection().execute(query).fetchall() == [(None,), (None,), ("signal",)]

    asyncio.run(run())


def test_new_database_makes_no_copy(tmp_path: Path) -> None:
    async def run() -> None:
        async with StatePersistence(_make_context(tmp_path), VirtualLedger()):
            pass

    asyncio.run(run())
    assert [p.name for p in tmp_path.glob("live_state*.sqlite")] == ["live_state.sqlite"]


def test_equity_peak_survives_a_restart(tmp_path: Path) -> None:
    async def run() -> None:
        async with StatePersistence(_make_context(tmp_path), VirtualLedger()) as state:
            state.persist_hwm(Decimal("123456.78"))
        async with StatePersistence(_make_context(tmp_path), VirtualLedger()) as state:
            assert state.load_hwm() == Decimal("123456.78")

    asyncio.run(run())


def test_order_ids_never_reach_the_request_id_range(tmp_path: Path) -> None:
    dispenser = OrderIdDispenser(db_path=tmp_path / "ids.sqlite", start_id=FIRST_LIVE_REQUEST_ID - 3)
    assert dispenser.allocate(3)[-1] == FIRST_LIVE_REQUEST_ID - 1
    with pytest.raises(ValueError, match="request ID range"):
        dispenser.allocate(1)
