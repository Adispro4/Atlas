"""Unit tests for StatePersistence.write_shutdown_snapshot().

Feature: graceful-shutdown
Property 12: Snapshot Write Independence — for any snapshot dict and any
combination of (audit_write_fails, incident_write_fails), the OTHER write
SHALL still be attempted.

Validates: Requirements 5.2, 5.3, 5.5, 5.6, 5.7
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / name, sqlite3.connect(str(path))
from typing import Any
from unittest.mock import MagicMock, patch

import pytest  # noqa: TC002 — used at runtime: pytest.raises, pytest fixtures
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger
from src.execution.state.state import StatePersistence


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_context(
    tmp_path: Path,
    *,
    state_db_name: str = "live_state.sqlite",
    audit_db_name: str | None = "audit.sqlite",
) -> LiveContext:
    """Create a LiveContext with tmp_path-based DB paths."""
    config_overrides: dict[str, Any] = {
        "storage": {"log_dir": str(tmp_path / "logs")},
    }
    config = SystemConfig(**config_overrides)
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=tmp_path / state_db_name,
        audit_db_path=tmp_path / audit_db_name if audit_db_name is not None else None,
    )


def _make_sp(tmp_path: Path, *, audit: bool = True) -> StatePersistence:
    """Create a StatePersistence (not yet opened)."""
    context = _make_context(tmp_path, audit_db_name="audit.sqlite" if audit else None)
    return StatePersistence(context, VirtualLedger())


def _open_sp_sync(sp: StatePersistence) -> StatePersistence:
    """Open the async context manager synchronously for testing."""
    return asyncio.run(sp.__aenter__())


def _close_sp_sync(sp: StatePersistence) -> None:
    """Close the async context manager synchronously."""
    asyncio.run(sp.__aexit__(None, None, None))


def _sample_snapshot() -> dict[str, object]:
    """Return a representative snapshot dict."""
    return {
        "strategy_states": {"sma_cross": "active", "rsi_mean": "paused"},
        "positions": {"sma_cross": {"AAPL": {"side": "LONG", "qty": "100"}}},
        "working_orders": [101, 102],
        "equity": str(Decimal("105432.50")),
        "high_water_mark": str(Decimal("108000.00")),
        "capital_summaries": None,
        "config_hash": "abc123def456",
        "shutdown_metadata": {
            "mode": "full",
            "trigger_source": "signal",
            "timestamp": "2026-09-24T15:55:00+00:00",
            "uptime_seconds": 3600.5,
        },
        "trading_mode": "paper",
    }


def _read_snapshot_rows(audit_db_path: Path) -> list[tuple[Any, ...]]:
    """Query all rows from shutdown_snapshots table."""
    conn = sqlite3.connect(str(audit_db_path))
    try:
        return conn.execute(
            "SELECT id, snapshot_json, shutdown_mode, trigger_source, created_at FROM shutdown_snapshots ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _find_incident_files(log_dir: Path) -> list[Path]:
    """Return all incident JSON files in logs/incidents/."""
    incidents_dir = log_dir / "incidents"
    if not incidents_dir.exists():
        return []
    return sorted(incidents_dir.glob("*_shutdown_snapshot.json"))


# ══════════════════════════════════════════════════════════════════════════════
# Happy path tests
# ══════════════════════════════════════════════════════════════════════════════


class TestWriteShutdownSnapshotHappyPath:
    """Both writes succeed under normal conditions."""

    def test_audit_row_created(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            sp.write_shutdown_snapshot(_sample_snapshot(), "full", "signal")
            rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
            assert len(rows) == 1
            row = rows[0]
            assert row[2] == "full"
            assert row[3] == "signal"
            assert row[4] is not None  # created_at is set
        finally:
            _close_sp_sync(sp)

    def test_audit_snapshot_json_contains_data(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            snapshot = _sample_snapshot()
            sp.write_shutdown_snapshot(snapshot, "pause", "programmatic")
            rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
            parsed = json.loads(rows[0][1])
            assert parsed["trading_mode"] == "paper"
            assert parsed["equity"] == str(Decimal("105432.50"))
        finally:
            _close_sp_sync(sp)

    def test_incident_file_created(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            sp.write_shutdown_snapshot(_sample_snapshot(), "full", "signal")
            files = _find_incident_files(tmp_path / "logs")
            assert len(files) == 1
        finally:
            _close_sp_sync(sp)

    def test_incident_file_contains_snapshot_data(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            snapshot = _sample_snapshot()
            sp.write_shutdown_snapshot(snapshot, "full", "dashboard")
            files = _find_incident_files(tmp_path / "logs")
            content = json.loads(files[0].read_text(encoding="utf-8"))
            assert content["event_type"] == "shutdown_snapshot"
            assert content["trading_mode"] == "paper"
            assert content["equity"] == str(Decimal("105432.50"))
        finally:
            _close_sp_sync(sp)

    def test_created_at_is_iso8601(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            sp.write_shutdown_snapshot(_sample_snapshot(), "full", "signal")
            rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
            created_at = rows[0][4]
            # ISO 8601 with timezone: 2026-09-24T15:55:00+00:00
            assert "T" in created_at
            assert "+" in created_at or "Z" in created_at
        finally:
            _close_sp_sync(sp)

    def test_decimal_values_serialized_as_strings(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            snapshot: dict[str, object] = {
                "equity": Decimal("99999.99"),
                "hwm": Decimal("100000.01"),
            }
            sp.write_shutdown_snapshot(snapshot, "full", "signal")
            rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
            parsed = json.loads(rows[0][1])
            # json.dumps(default=str) converts Decimal to string repr
            assert parsed["equity"] == "99999.99"
            assert parsed["hwm"] == "100000.01"
        finally:
            _close_sp_sync(sp)

    def test_mode_and_trigger_stored_correctly(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            sp.write_shutdown_snapshot(_sample_snapshot(), "pause", "dashboard")
            rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
            assert rows[0][2] == "pause"
            assert rows[0][3] == "dashboard"
        finally:
            _close_sp_sync(sp)


# ══════════════════════════════════════════════════════════════════════════════
# Write independence tests (Property 12)
# ══════════════════════════════════════════════════════════════════════════════


class TestSnapshotWriteIndependence:
    """Failure of one write must not prevent the other."""

    def test_audit_failure_still_writes_incident(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            # Force audit write to fail by corrupting the audit DB path
            sp._audit_db_path = tmp_path / "nonexistent_dir" / "nested" / "audit.sqlite"
            with caplog.at_level("ERROR"):
                sp.write_shutdown_snapshot(_sample_snapshot(), "full", "signal")
            # Audit write should have failed with ERROR log
            assert "Failed to write shutdown snapshot to audit.sqlite" in caplog.text
            # Incident file should still exist
            files = _find_incident_files(tmp_path / "logs")
            assert len(files) == 1
        finally:
            _close_sp_sync(sp)

    def test_incident_failure_still_writes_audit(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            with (
                patch.object(sp, "_write_incident", side_effect=OSError("disk full")),
                caplog.at_level("WARNING"),
            ):
                sp.write_shutdown_snapshot(_sample_snapshot(), "full", "signal")
            # Incident write should have failed with WARNING log
            assert "Failed to write shutdown snapshot to incidents/" in caplog.text
            # Audit row should still exist
            rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
            assert len(rows) == 1
        finally:
            _close_sp_sync(sp)

    def test_both_fail_no_exception_propagated(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            sp._audit_db_path = tmp_path / "nonexistent_dir" / "nested" / "audit.sqlite"
            with (
                patch.object(sp, "_write_incident", side_effect=OSError("disk full")),
                caplog.at_level("WARNING"),
            ):
                # Must not raise
                sp.write_shutdown_snapshot(_sample_snapshot(), "full", "signal")
            assert "Failed to write shutdown snapshot to audit.sqlite" in caplog.text
            assert "Failed to write shutdown snapshot to incidents/" in caplog.text
        finally:
            _close_sp_sync(sp)

    def test_audit_disabled_skips_write1_still_writes_incident(self, tmp_path: Path) -> None:
        sp = _make_sp(tmp_path, audit=False)
        _open_sp_sync(sp)
        try:
            sp.write_shutdown_snapshot(_sample_snapshot(), "full", "signal")
            # No audit DB configured, so no audit row
            assert not (tmp_path / "audit.sqlite").exists() or _read_snapshot_rows(tmp_path / "audit.sqlite") == []
            # Incident file should still be written
            files = _find_incident_files(tmp_path / "logs")
            assert len(files) == 1
        finally:
            _close_sp_sync(sp)


# ══════════════════════════════════════════════════════════════════════════════
# Property 12 — Hypothesis
# ══════════════════════════════════════════════════════════════════════════════


class TestSnapshotWriteIndependenceProperty12:
    """Hypothesis property test for write independence.

    # Feature: graceful-shutdown, Property 12: Snapshot Write Independence
    """

    @given(
        audit_fails=st.booleans(),
        incident_fails=st.booleans(),
    )
    @settings(max_examples=20)
    def test_each_write_attempted_independently(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        audit_fails: bool,
        incident_fails: bool,
    ) -> None:
        """For any failure combo, the OTHER write is still attempted."""
        tmp_path = tmp_path_factory.mktemp("snapshot")
        sp = _make_sp(tmp_path)
        _open_sp_sync(sp)
        try:
            audit_call_count = 0
            incident_call_count = 0

            original_write_incident = sp._write_incident

            def _tracking_incident(**kwargs: Any) -> None:
                nonlocal incident_call_count
                incident_call_count += 1
                if incident_fails:
                    raise OSError("simulated incident failure")
                original_write_incident(**kwargs)

            if audit_fails:
                sp._audit_db_path = tmp_path / "no" / "such" / "dir" / "audit.sqlite"

            # Wrap to count audit attempts
            original_audit_path = sp._audit_db_path

            def _counting_connect(path_str: str) -> sqlite3.Connection:
                nonlocal audit_call_count
                if path_str == str(original_audit_path):
                    audit_call_count += 1
                return _orig_connect(path_str)

            _orig_connect = sqlite3.connect

            with (
                patch.object(sp, "_write_incident", side_effect=_tracking_incident),
                patch("src.execution.state.state.sqlite3.connect", side_effect=_counting_connect)
                if sp._audit_enabled
                else patch("builtins.None", create=True),
            ):
                sp.write_shutdown_snapshot({"key": "value"}, "full", "signal")

            # Incident write always attempted regardless of audit failure
            assert incident_call_count == 1

            # Audit write attempted if enabled, regardless of incident failure
            if sp._audit_enabled:
                assert audit_call_count >= 1
        finally:
            _close_sp_sync(sp)
