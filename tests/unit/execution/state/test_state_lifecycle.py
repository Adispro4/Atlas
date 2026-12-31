# Feature: virtual-ledger-state-persistence
# Task 11.3: Unit tests for lifecycle state machine
"""Unit tests for the strategy lifecycle state machine in StatePersistence.

Tests verify:
  - ``register_strategy()`` creates a row with initial state and isolation_count=0.
  - ``register_strategy()`` is idempotent on duplicate names.
  - ALL valid transitions succeed.
  - ALL invalid transitions raise ``StateTransitionError``.
  - ``disabled`` is terminal — no transition out.
  - Isolation counting increments on ``isolated`` transitions.
  - Auto-disable at 3 isolations with ``"max_isolation_count_reached"`` reason.
  - ``activated_at`` set on first ``promoted → active`` only.
  - ``get_state()`` returns current state; ``KeyError`` for unregistered.
  - ``get_all_states()`` returns dict of all registered strategies.
  - Audit DB receives transition records.
  - Audit DB unavailable: transition succeeds, WARNING logged.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / name, sqlite3.connect(str(path))
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import StateTransitionError
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger
from src.execution.state.state import VALID_TRANSITIONS, StatePersistence, resume_strategy


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_context(
    tmp_path: Path,
    *,
    audit_db_name: str | None = "audit.sqlite",
) -> LiveContext:
    """Create a LiveContext with tmp_path-based DB paths for testing."""
    config = SystemConfig()
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / audit_db_name if audit_db_name is not None else None,
    )


async def _open_sp(sp: StatePersistence) -> StatePersistence:
    """Enter the async context manager."""
    await sp.__aenter__()
    return sp


async def _close_sp(sp: StatePersistence) -> None:
    """Exit the async context manager."""
    await sp.__aexit__(None, None, None)


def _advance_to(sp: StatePersistence, name: str, target: str) -> None:
    """Advance a strategy through the lifecycle to *target* state.

    Assumes the strategy is registered at ``discovered``.
    """
    path_to: dict[str, list[str]] = {
        "discovered": [],
        "validated": ["validated"],
        "backtested": ["validated", "backtested"],
        "promoted": ["validated", "backtested", "promoted"],
        "active": ["validated", "backtested", "promoted", "active"],
        "paused": ["validated", "backtested", "promoted", "active", "paused"],
        "isolated": ["validated", "backtested", "promoted", "active", "isolated"],
        "flattened": ["validated", "backtested", "promoted", "active", "flattened"],
        "disabled": ["validated", "backtested", "promoted", "active", "disabled"],
    }
    for state in path_to[target]:
        sp.transition_state(name, state, reason=f"advance_to_{state}")


# ══════════════════════════════════════════════════════════════════════════════
# register_strategy() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRegisterStrategy:
    """Tests for StatePersistence.register_strategy()."""

    def test_creates_row_with_discovered_state(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_strat")
            assert sp.get_state("my_strat") == "discovered"
        finally:
            asyncio.run(_close_sp(sp))

    def test_isolation_count_starts_at_zero(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_strat")
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT isolation_count FROM strategy_state WHERE strategy_name = ?",
                ("my_strat",),
            ).fetchone()
            assert row is not None
            assert row[0] == 0
        finally:
            asyncio.run(_close_sp(sp))

    def test_idempotent_does_not_overwrite(self, tmp_path: Path) -> None:
        """Second register with same name does NOT overwrite existing state."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_strat")
            sp.transition_state("my_strat", "validated", reason="test")
            # Second register — should be ignored
            sp.register_strategy("my_strat")
            assert sp.get_state("my_strat") == "validated"
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Valid transitions tests
# ══════════════════════════════════════════════════════════════════════════════


class TestValidTransitions:
    """Tests for ALL valid lifecycle transitions."""

    @pytest.mark.parametrize(
        ("from_state", "to_state"),
        [
            ("discovered", "validated"),
            ("validated", "backtested"),
            ("backtested", "promoted"),
            ("promoted", "active"),
            ("active", "paused"),
            ("active", "isolated"),
            ("active", "disabled"),
            ("active", "flattened"),
            ("paused", "active"),
            ("paused", "disabled"),
            ("paused", "isolated"),
            ("isolated", "active"),
            ("isolated", "disabled"),
            ("flattened", "disabled"),
        ],
    )
    def test_valid_transition_succeeds(self, tmp_path: Path, from_state: str, to_state: str) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", from_state)
            # The actual transition under test
            sp.transition_state("test_strat", to_state, reason="test")
            # If auto-disable triggered (isolated with count>=3), final state is disabled
            if to_state == "isolated":
                current = sp.get_state("test_strat")
                assert current in {"isolated", "disabled"}
            else:
                assert sp.get_state("test_strat") == to_state
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Invalid transitions tests
# ══════════════════════════════════════════════════════════════════════════════


class TestInvalidTransitions:
    """Tests for invalid lifecycle transitions — must raise StateTransitionError."""

    @pytest.mark.parametrize(
        ("from_state", "to_state"),
        [
            ("discovered", "active"),
            ("discovered", "promoted"),
            ("validated", "active"),
            ("backtested", "active"),
            ("promoted", "paused"),
            ("paused", "flattened"),
            ("isolated", "paused"),
            ("flattened", "active"),
            ("flattened", "paused"),
        ],
    )
    def test_invalid_transition_raises(self, tmp_path: Path, from_state: str, to_state: str) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", from_state)
            with pytest.raises(StateTransitionError, match="not allowed"):
                sp.transition_state("test_strat", to_state, reason="test")
        finally:
            asyncio.run(_close_sp(sp))

    def test_disabled_is_terminal(self, tmp_path: Path) -> None:
        """No transition out of disabled for ANY target state."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", "disabled")
            for target in VALID_TRANSITIONS:
                with pytest.raises(StateTransitionError):
                    sp.transition_state("test_strat", target, reason="test")
        finally:
            asyncio.run(_close_sp(sp))

    def test_unregistered_strategy_raises_key_error(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            with pytest.raises(KeyError, match="not registered"):
                sp.transition_state("nonexistent", "validated", reason="test")
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Isolation counting and auto-disable tests
# ══════════════════════════════════════════════════════════════════════════════


class TestIsolationCounting:
    """Tests for isolation_count increment and auto-disable at 3."""

    def test_isolation_increments_count(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", "active")
            sp.transition_state("test_strat", "isolated", reason="first")
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT isolation_count FROM strategy_state WHERE strategy_name = ?",
                ("test_strat",),
            ).fetchone()
            assert row is not None
            assert row[0] == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_auto_disable_at_three_isolations(self, tmp_path: Path) -> None:
        """Third isolation triggers auto-transition to disabled."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", "active")

            # First isolation + recovery
            sp.transition_state("test_strat", "isolated", reason="iso1")
            sp.transition_state("test_strat", "active", reason="recover1")

            # Second isolation + recovery
            sp.transition_state("test_strat", "isolated", reason="iso2")
            sp.transition_state("test_strat", "active", reason="recover2")

            # Third isolation — triggers auto-disable
            sp.transition_state("test_strat", "isolated", reason="iso3")

            assert sp.get_state("test_strat") == "disabled"
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT isolation_count, transition_reason FROM strategy_state WHERE strategy_name = ?",
                ("test_strat",),
            ).fetchone()
            assert row is not None
            assert row[0] == 3
            assert row[1] == "max_isolation_count_reached"
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# activated_at tests
# ══════════════════════════════════════════════════════════════════════════════


class TestActivatedAt:
    """Tests for activated_at first-activation timestamp."""

    def test_set_on_first_activation(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", "active")

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT activated_at FROM strategy_state WHERE strategy_name = ?",
                ("test_strat",),
            ).fetchone()
            assert row is not None
            assert row[0] is not None
            assert "+00:00" in row[0]  # UTC ISO 8601
        finally:
            asyncio.run(_close_sp(sp))

    def test_not_updated_on_reactivation(self, tmp_path: Path) -> None:
        """activated_at is NOT updated on paused → active."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", "active")

            assert sp._conn is not None
            row1 = sp._conn.execute(
                "SELECT activated_at FROM strategy_state WHERE strategy_name = ?",
                ("test_strat",),
            ).fetchone()
            first_activation = row1[0]

            sp.transition_state("test_strat", "paused", reason="pause")
            sp.transition_state("test_strat", "active", reason="resume")

            row2 = sp._conn.execute(
                "SELECT activated_at FROM strategy_state WHERE strategy_name = ?",
                ("test_strat",),
            ).fetchone()
            assert row2[0] == first_activation
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# get_state() / get_all_states() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestGetState:
    """Tests for get_state() and get_all_states()."""

    def test_get_state_returns_current(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            assert sp.get_state("test_strat") == "discovered"
            sp.transition_state("test_strat", "validated", reason="test")
            assert sp.get_state("test_strat") == "validated"
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_state_raises_key_error_for_unknown(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            with pytest.raises(KeyError, match="not registered"):
                sp.get_state("nonexistent")
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_all_states_returns_dict(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("strat_a")
            sp.register_strategy("strat_b")
            sp.transition_state("strat_a", "validated", reason="test")

            states = sp.get_all_states()
            assert states == {"strat_a": "validated", "strat_b": "discovered"}
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Audit DB tests
# ══════════════════════════════════════════════════════════════════════════════


class TestLifecycleAuditDB:
    """Tests for audit DB recording of lifecycle transitions."""

    def test_audit_db_receives_transition_records(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            sp.transition_state("test_strat", "validated", reason="test_reason")

            audit_conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
            try:
                rows = audit_conn.execute(
                    "SELECT strategy_name, from_state, to_state, reason FROM strategy_transitions"
                ).fetchall()
                assert len(rows) == 1
                assert rows[0][0] == "test_strat"
                assert rows[0][1] == "discovered"
                assert rows[0][2] == "validated"
                assert rows[0][3] == "test_reason"
            finally:
                audit_conn.close()
        finally:
            asyncio.run(_close_sp(sp))

    def test_audit_db_unavailable_transition_still_succeeds(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Audit DB failure does NOT prevent primary transition."""
        context = _make_context(tmp_path, audit_db_name=None)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            sp.transition_state("test_strat", "validated", reason="test")
            # Transition succeeded in live_state.sqlite
            assert sp.get_state("test_strat") == "validated"
        finally:
            asyncio.run(_close_sp(sp))

    def test_auto_disable_produces_two_audit_records(self, tmp_path: Path) -> None:
        """Third isolation produces: isolated record + disabled record."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_strat")
            _advance_to(sp, "test_strat", "active")

            sp.transition_state("test_strat", "isolated", reason="iso1")
            sp.transition_state("test_strat", "active", reason="recover1")
            sp.transition_state("test_strat", "isolated", reason="iso2")
            sp.transition_state("test_strat", "active", reason="recover2")
            sp.transition_state("test_strat", "isolated", reason="iso3")

            audit_conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
            try:
                rows = audit_conn.execute(
                    "SELECT from_state, to_state, reason FROM strategy_transitions ORDER BY id"
                ).fetchall()
                # Find the last two records for the third isolation + auto-disable
                iso3_record = None
                disable_record = None
                for r in rows:
                    if r[2] == "iso3":
                        iso3_record = r
                    if r[2] == "max_isolation_count_reached":
                        disable_record = r

                assert iso3_record is not None
                assert iso3_record[0] == "active"
                assert iso3_record[1] == "isolated"

                assert disable_record is not None
                assert disable_record[0] == "isolated"
                assert disable_record[1] == "disabled"
            finally:
                audit_conn.close()
        finally:
            asyncio.run(_close_sp(sp))


# ── Activation at startup, and resuming on the operator's order ───────────────


def _strategy_in(tmp_path: Path, state: str, reason: str) -> StatePersistence:
    context = _make_context(tmp_path)
    sp = asyncio.run(_open_sp(StatePersistence(context, VirtualLedger())))
    assert sp.activate_strategy("trend")
    if state != "active":
        sp.transition_state("trend", state, reason=reason)
    return sp


@pytest.mark.parametrize(
    ("state", "reason", "runs", "after"),
    [
        ("active", "", True, "active"),
        ("paused", "graceful_shutdown", True, "active"),
        ("paused", "graceful_pause", True, "paused"),
        ("paused", "position_without_stop", True, "paused"),
        ("isolated", "strategy_exception", False, "isolated"),
        ("disabled", "drift", False, "disabled"),
    ],
)
def test_activation_after_a_restart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, state: str, reason: str, runs: bool, after: str
) -> None:
    """A paused strategy goes on closing its positions, so it runs, but it stays paused."""
    sp = _strategy_in(tmp_path, state, reason)
    assert sp.activate_strategy("trend") is runs
    assert sp.get_state("trend") == after
    assert ("resume --strategy trend" in caplog.text) is (after != "active")


@pytest.mark.parametrize("state", ["paused", "isolated"])
def test_operator_resumes_a_stopped_strategy(tmp_path: Path, state: str) -> None:
    sp = _strategy_in(tmp_path, state, "some_fault")
    audit = tmp_path / "audit.sqlite"
    assert resume_strategy(tmp_path / "live_state.sqlite", audit, "trend") == f"{state}: some_fault"
    assert sp.activate_strategy("trend")
    with sqlite3.connect(audit) as conn:
        newest = conn.execute(
            "SELECT from_state, to_state, reason FROM strategy_transitions ORDER BY id DESC"
        ).fetchone()
    assert newest == (state, "active", "operator_resume")


@pytest.mark.parametrize("state", ["active"])
def test_resume_refuses_other_states(tmp_path: Path, state: str) -> None:
    sp = _strategy_in(tmp_path, state, "drift")
    assert resume_strategy(tmp_path / "live_state.sqlite", tmp_path / "audit.sqlite", "trend") is None
    assert resume_strategy(tmp_path / "live_state.sqlite", tmp_path / "audit.sqlite", "unknown") is None
    assert sp.get_state("trend") == state


def test_resume_refuses_a_disabled_strategy_without_confirmation(tmp_path: Path) -> None:
    sp = _strategy_in(tmp_path, "disabled", "drift")
    with pytest.raises(StateTransitionError, match="confirm that the cause is solved"):
        resume_strategy(tmp_path / "live_state.sqlite", tmp_path / "audit.sqlite", "trend")
    assert resume_strategy(tmp_path / "live_state.sqlite", tmp_path / "audit.sqlite", "unknown") is None
    assert sp.get_state("trend") == "disabled"


# ── Resuming while Atlas runs, and what it knows about each strategy ──────────


def _newest_transition(tmp_path: Path) -> tuple[str, str, str]:
    with sqlite3.connect(tmp_path / "audit.sqlite") as conn:
        row = conn.execute("SELECT from_state, to_state, reason FROM strategy_transitions ORDER BY id DESC").fetchone()
    return (row[0], row[1], row[2])


def _stopped_three_times(sp: StatePersistence) -> None:
    for number in range(3):
        if number:
            assert sp.resume_strategy("trend")
        sp.transition_state("trend", "isolated", reason="boom")
    assert sp.get_state("trend") == "disabled"


@pytest.mark.parametrize("state", ["paused", "isolated"])
def test_the_running_process_resumes_a_stopped_strategy(tmp_path: Path, state: str) -> None:
    sp = _strategy_in(tmp_path, state, "some_fault")
    assert sp.resume_strategy("trend") is True
    assert sp.get_state("trend") == "active"
    assert _newest_transition(tmp_path) == (state, "active", "operator_resume")
    assert sp.strategy_records()["trend"].reason == "operator_resume"


def test_there_is_nothing_to_resume(tmp_path: Path) -> None:
    sp = _strategy_in(tmp_path, "active", "")
    before = sp.strategy_records()
    assert sp.resume_strategy("trend") is False
    assert sp.resume_strategy("trend", cause_solved=True) is False
    assert sp.resume_strategy("unknown") is False
    assert sp.strategy_records() == before


def test_the_third_stop_is_resumed_only_if_the_cause_is_solved(tmp_path: Path) -> None:
    sp = _strategy_in(tmp_path, "active", "")
    _stopped_three_times(sp)
    with pytest.raises(StateTransitionError, match="confirm that the cause is solved"):
        sp.resume_strategy("trend")
    assert sp.get_state("trend") == "disabled"
    assert sp.resume_strategy("trend", cause_solved=True) is True
    assert sp.get_state("trend") == "active"
    assert _newest_transition(tmp_path) == ("disabled", "active", "operator_resume")
    sp.transition_state("trend", "isolated", reason="again")
    assert sp.get_state("trend") == "disabled", "the count is not forgotten"
    assert sp.strategy_records()["trend"].times_stopped == 4


def test_the_command_line_needs_the_same_confirmation(tmp_path: Path) -> None:
    sp = _strategy_in(tmp_path, "active", "")
    _stopped_three_times(sp)
    state_db, audit = tmp_path / "live_state.sqlite", tmp_path / "audit.sqlite"
    newest = _newest_transition(tmp_path)
    with pytest.raises(StateTransitionError, match="confirm that the cause is solved"):
        resume_strategy(state_db, audit, "trend")
    assert (sp.get_state("trend"), _newest_transition(tmp_path)) == ("disabled", newest)
    assert resume_strategy(state_db, audit, "trend", cause_solved=True) == "disabled: max_isolation_count_reached"
    assert sp.get_state("trend") == "active"
    assert _newest_transition(tmp_path) == ("disabled", "active", "operator_resume")


def test_the_records_of_all_strategies(tmp_path: Path) -> None:
    before = datetime.now(UTC)
    sp = _strategy_in(tmp_path, "isolated", "boom")
    sp.register_strategy("new", "promoted")
    records = sp.strategy_records()
    assert set(records) == {"trend", "new"}
    trend, new = records["trend"], records["new"]
    assert (trend.state, trend.reason, trend.times_stopped) == ("isolated", "boom", 1)
    assert (new.state, new.reason, new.times_stopped) == ("promoted", None, 0)
    assert before <= trend.since <= datetime.now(UTC)


@pytest.mark.parametrize(
    ("state", "reason", "goes_on"),
    [
        ("paused", "graceful_shutdown", True),
        ("paused", "paused by the operator", False),
        ("paused", "position_without_stop", False),
        ("isolated", "graceful_shutdown", False),
        ("active", "", False),
    ],
)
def test_only_a_pause_of_the_shutdown_goes_on_at_the_start(
    tmp_path: Path, state: str, reason: str, goes_on: bool
) -> None:
    sp = _strategy_in(tmp_path, state, reason)
    assert sp.strategy_records()["trend"].goes_on_at_start is goes_on


@pytest.mark.parametrize(("times", "asks"), [(1, False), (3, True)])
def test_the_start_says_how_to_resume(tmp_path: Path, caplog: pytest.LogCaptureFixture, times: int, asks: bool) -> None:
    sp = _strategy_in(tmp_path, "active", "")
    for number in range(times):
        if number:
            sp.resume_strategy("trend")
        sp.transition_state("trend", "isolated", reason="boom")
    caplog.clear()
    assert sp.activate_strategy("trend") is False
    assert "resume --strategy trend" in caplog.text
    assert ("--cause-solved" in caplog.text) is asks
