"""What the drift check keeps in ``live_state.sqlite``, and the databases that it changes (R73, R101)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from src.core.drift import Level, Standing
from src.execution.state.drift_records import DriftRecords, OrderCost, Session
from src.execution.state.state import resume_strategy
from tests.unit.execution.state.test_currency_state import _open, _run


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from src.execution.state.state import StatePersistence


DAY = date(2026, 12, 29)
DRIFT_TABLES = {"drift_sessions", "drift_prompts", "size_changes", "position_sizes", "drift_orders"}


def _with(tmp_path: Path, body: Callable[[StatePersistence, DriftRecords], None]) -> None:
    async def run() -> None:
        async with _open(tmp_path) as (state, _ledger):
            body(state, DriftRecords(state.get_connection()))

    _run(run)


def _prompts(state: StatePersistence) -> list[tuple[Any, ...]]:
    query = "SELECT strategy_name, release_id, answer, note FROM drift_prompts ORDER BY id"
    return state.get_connection().execute(query).fetchall()


def _ask(records: DriftRecords, name: str = "trend", release: str = "r1") -> int:
    records.ask(name, release, DAY, Level.LOOK, "it fell", None)
    prompt = records.open_prompt(name)
    assert prompt is not None
    return prompt


# ── Checks ───────────────────────────────────────────────────────────────


def test_a_check_comes_back_as_it_was_saved(tmp_path: Path) -> None:
    first = Session(DAY, 20_000.0, {}, begins=True, signs=[])
    second = Session(
        DAY + timedelta(days=1),
        19_000.0,
        {"AAPL": -10.5},
        daily_return=-0.0005,
        fall=0.03,
        highest_on=DAY,
        limits=(0.02, 0.04),
        level=Level.LOOK,
        signs=["a sign"],
        standing=Standing(Level.LOOK, 0.03),
        could_open=True,
        score=0.9,
    )

    def body(_state: StatePersistence, records: DriftRecords) -> None:
        for session in (first, second):
            records.add_session("trend", "r1", session)
        records.add_session("trend", "r0", first)
        assert records.sessions("trend", "r1") == [first, second]
        assert records.sessions("other", "r1") == []

    _with(tmp_path, body)


def test_measuring_begins_for_a_new_release_and_after_it_was_asked_for(tmp_path: Path) -> None:
    def body(state: StatePersistence, records: DriftRecords) -> None:
        state.activate_strategy("trend")
        assert records.must_begin("trend", "r1")
        records.add_session("trend", "r1", Session(DAY, 1.0, {}))
        assert records.must_begin("trend", "r1"), "a row that does not begin the measuring is no start"
        records.add_session("trend", "r1", Session(DAY, 1.0, {}, begins=True))
        assert not records.must_begin("trend", "r1")
        assert records.must_begin("trend", "r2")

        state.transition_state("trend", "paused", reason="drift check: fall of 5.0%")
        assert state.resume_strategy("trend")
        assert records.must_begin("trend", "r1")
        records.add_session("trend", "r1", Session(DAY, 1.0, {}, begins=True))
        assert not records.must_begin("trend", "r1")

    _with(tmp_path, body)


@pytest.mark.parametrize("how", ["running", "command line"])
@pytest.mark.parametrize(
    ("reason", "anew"),
    [
        ("drift check: fall of 5.0%, limit 3.9%", True),
        ("paused by the operator", False),
        ("about drift check: x", False),
    ],
)
def test_only_resuming_after_the_drift_check_measures_anew(tmp_path: Path, how: str, reason: str, anew: bool) -> None:
    def pause(state: StatePersistence, _records: DriftRecords) -> None:
        state.activate_strategy("trend")
        state.transition_state("trend", "paused", reason=reason)
        if how == "running":
            assert state.resume_strategy("trend")

    _with(tmp_path, pause)
    if how == "command line":
        assert resume_strategy(tmp_path / "live_state.sqlite", tmp_path / "audit.sqlite", "trend") is not None

    with sqlite3.connect(tmp_path / "live_state.sqlite") as conn:
        [(since,)] = conn.execute("SELECT measuring_since FROM strategy_state").fetchall()
    assert (since is not None) is anew
    if anew:
        assert datetime.fromisoformat(since) <= datetime.now(UTC)


# ── Prompts ──────────────────────────────────────────────────────────────


def test_a_new_prompt_replaces_the_open_one(tmp_path: Path) -> None:
    def body(state: StatePersistence, records: DriftRecords) -> None:
        first = _ask(records)
        _ask(records, "other")
        second = _ask(records)
        assert second != first
        assert [(row[0], row[2]) for row in _prompts(state)] == [
            ("trend", "replaced"),
            ("other", None),
            ("trend", None),
        ]

    _with(tmp_path, body)


def test_prompts_of_other_releases_are_closed(tmp_path: Path) -> None:
    def body(state: StatePersistence, records: DriftRecords) -> None:
        _ask(records)
        records.replace_prompts("trend", but_of="r1")
        assert records.open_prompt("trend") is not None
        records.replace_prompts("trend", but_of="r2")
        assert records.open_prompt("trend") is None
        assert _prompts(state)[0][2] == "replaced"

    _with(tmp_path, body)


def test_an_answer_is_saved_once(tmp_path: Path) -> None:
    def body(state: StatePersistence, records: DriftRecords) -> None:
        prompt = _ask(records)
        records.answer(prompt, "keep", "the news is over")
        records.answer(prompt, "pause", "too late")
        assert _prompts(state) == [("trend", "r1", "keep", "the news is over")]
        assert records.open_prompt("trend") is None
        records.answer(_ask(records), "pause", "")
        assert _prompts(state)[-1][3] is None

    _with(tmp_path, body)


# ── Sizes, orders and trades ─────────────────────────────────────────────


def test_a_position_size_is_replaced_and_removed(tmp_path: Path) -> None:
    def body(_state: StatePersistence, records: DriftRecords) -> None:
        sizes = (Decimal("0.5"), Decimal(190), Decimal(95))
        records.save_position_size("trend", "AAPL", sizes)
        records.save_position_size("trend", "AAPL", sizes)
        assert records.position_sizes() == {("trend", "AAPL"): sizes}
        records.save_position_size("trend", "AAPL", None)
        assert records.position_sizes() == {}

    _with(tmp_path, body)


def test_the_cost_of_an_order_is_kept_once(tmp_path: Path) -> None:
    def body(_state: StatePersistence, records: DriftRecords) -> None:
        cost = OrderCost(7, "AAPL", DAY, 100.0, 100.1, 10.0, 5.0)
        records.add_costs("trend", "r1", [cost])
        records.add_costs("trend", "r1", [cost, OrderCost(8, "AAPL", DAY, 100.0, 100.0, 0.0, 5.0)])
        assert records.costs("trend", "r1") == [(10.0, 5.0), (0.0, 5.0)]
        assert records.costs("trend", "r2") == []

    _with(tmp_path, body)


def _trade(state: StatePersistence, when: str, *, symbol: str = "AAPL", exit_reason: str | None = None) -> None:
    conn = state.get_connection()
    conn.execute(
        "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
        "price_pnl_gbp, currency_pnl_gbp, commission_gbp, exit_reason, release_id) "
        "VALUES ('trend', ?, ?, 'SELL', 10, 100, 1, 50, -5, 2, ?, 'r1')",
        (symbol, when, exit_reason),
    )
    conn.commit()


def test_what_was_taken_is_the_profit_after_commissions(tmp_path: Path) -> None:
    def body(state: StatePersistence, records: DriftRecords) -> None:
        _trade(state, "2026-12-29T15:00:00+00:00")
        _trade(state, "2026-12-30T15:00:00+00:00")
        _trade(state, "2026-12-30T15:00:00+00:00", symbol="MSFT")
        assert records.taken("trend", "GBP") == {"AAPL": Decimal(86), "MSFT": Decimal(43)}
        assert records.taken("other", "GBP") == {}

    _with(tmp_path, body)


def test_fills_and_closings_are_those_of_the_time(tmp_path: Path) -> None:
    since, until = datetime(2026, 12, 29, tzinfo=UTC), datetime(2026, 12, 30, tzinfo=UTC)

    def body(state: StatePersistence, records: DriftRecords) -> None:
        for when in ("2026-12-28T23:59:59", "2026-12-29T00:00:00", "2026-12-30T00:00:00"):
            _trade(state, f"{when}+00:00")
        _trade(state, "2026-12-29T12:00:00+00:00", exit_reason="signal")
        assert [row[0] for row in records.fills("trend", since, until)] == ["AAPL", "AAPL"]
        assert records.closing_times("trend", "r1", since) == [("AAPL", datetime(2026, 12, 29, 12, tzinfo=UTC))]
        assert records.closing_times("trend", "r2", since) == []

    _with(tmp_path, body)


# ── Databases of an older version ────────────────────────────────────────


def _sql(database: Path, *statements: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(database)
    with connection:
        for statement in statements:
            rows = connection.execute(statement).fetchall()
    connection.close()
    return rows


def _tables(database: Path) -> set[str]:
    return {name for (name,) in _sql(database, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_migration_from_version_6_adds_the_drift_check_and_keeps_the_data(tmp_path: Path) -> None:
    database = tmp_path / "live_state.sqlite"

    def first(state: StatePersistence, _records: DriftRecords) -> None:
        state.activate_strategy("trend")
        _trade(state, "2026-12-29T15:00:00+00:00")

    _with(tmp_path, first)
    _sql(
        database,
        *(f"DROP TABLE {table}" for table in DRIFT_TABLES),
        "ALTER TABLE strategy_state DROP COLUMN measuring_since",
        "DELETE FROM schema_version WHERE version = 7",
    )

    def second(state: StatePersistence, records: DriftRecords) -> None:
        assert state.strategy_records()["trend"].state == "active"
        assert records.taken("trend", "GBP") == {"AAPL": Decimal(43)}
        assert records.must_begin("trend", "r1")

    _with(tmp_path, second)
    _with(tmp_path, second)
    assert _tables(database) >= DRIFT_TABLES
    assert _sql(database, "SELECT MAX(version), COUNT(*) FROM schema_version WHERE version >= 7") == [(7, 1)]


def test_migration_of_the_audit_database_drops_the_table_of_the_old_monitor(tmp_path: Path) -> None:
    database = tmp_path / "audit.sqlite"
    _with(tmp_path, lambda _state, _records: None)
    _sql(
        database,
        "CREATE TABLE drift_evaluations (id INTEGER PRIMARY KEY, strategy_name TEXT)",
        "DELETE FROM schema_version WHERE version = 5",
    )
    kept = _tables(database) - {"drift_evaluations"}

    _with(tmp_path, lambda _state, _records: None)

    assert _tables(database) == kept
    assert _sql(database, "SELECT MAX(version) FROM schema_version") == [(5,)]
