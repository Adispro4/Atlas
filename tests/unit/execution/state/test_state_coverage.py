# Feature: virtual-ledger-state-persistence
# Review T2: Coverage gap tests for src/execution/state.py
"""Tests targeting uncovered defensive error paths in StatePersistence.

These tests cover lines missed by the functional and property test suites:
  - _open_connection() OSError/OperationalError branches
  - _configure_pragmas() DatabaseError delegation
  - _check_integrity() notifier failure path
  - _attempt_backup_restore() copy-then-rename failure
  - _restore_from_backup() OSError + temp cleanup
  - _init_audit_db() OSError path
  - _heartbeat_loop() consecutive failure escalation
  - stop_heartbeat() final flush failure
  - _row_to_position() PrecisionError in query methods
  - get_position_summary() PrecisionError fallback
  - get_trades() PrecisionError skip
  - _write_incident() failure path
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.alerts import alert_of
from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import StateCorruptionError, StateError
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.state.state import SHUTDOWN_PAUSE_REASON, StatePersistence


# ── Shared helpers ────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The config's ./logs folder, where incident files go, is relative."""
    monkeypatch.chdir(tmp_path)


def _make_context(
    tmp_path: Path,
    *,
    audit_db_name: str | None = "audit.sqlite",
    max_backup_count: int = 5,
    notifier: object | None = None,
    heartbeat_interval_sec: int = 30,
) -> LiveContext:
    """Create a LiveContext with tmp_path-based DB paths for testing."""
    config_data: dict[str, Any] = {
        "storage": {
            "max_backup_count": max_backup_count,
            "heartbeat_interval_sec": heartbeat_interval_sec,
        },
    }
    config = SystemConfig(**config_data)
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / audit_db_name if audit_db_name is not None else None,
        notifier=notifier,
    )


def _sample_position(
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    *,
    quantity: Decimal = Decimal("100"),
) -> VirtualPosition:
    """Create a sample VirtualPosition for testing."""
    now = datetime.now(UTC)
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side="LONG" if quantity > 0 else "SHORT",
        quantity=quantity,
        avg_entry_price=Decimal("150.00"),
        entry_time=now,
        last_update_time=now,
        perm_id=12345,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("10.50"),
    )


async def _open_sp(sp: StatePersistence) -> None:
    await sp.__aenter__()


async def _close_sp(sp: StatePersistence) -> None:
    await sp.__aexit__(None, None, None)


# ═══════════════════════════════════════════════════════════════════════════════
# T2-2: _open_connection() OSError paths (lines 272-275, 279-282)
# ═══════════════════════════════════════════════════════════════════════════════


class TestOpenConnectionFailures:
    """Cover _open_connection() mkdir OSError and connect OperationalError."""

    def test_mkdir_oserror_raises_state_error(self, tmp_path: Path) -> None:
        """mkdir failure → CRITICAL log + StateError."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        with (
            patch.object(Path, "mkdir", side_effect=OSError("Permission denied")),
            pytest.raises(StateError, match="Cannot create state DB directory"),
        ):
            asyncio.run(_open_sp(sp))

    def test_connect_operational_error_raises_state_error(self, tmp_path: Path) -> None:
        """sqlite3.connect OperationalError → CRITICAL log + StateError."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        with (
            patch("src.execution.state.state.sqlite3.connect", side_effect=sqlite3.OperationalError("disk I/O error")),
            pytest.raises(StateError, match="Cannot open state database"),
        ):
            asyncio.run(_open_sp(sp))

    def test_connect_oserror_raises_state_error(self, tmp_path: Path) -> None:
        """sqlite3.connect OSError → CRITICAL log + StateError."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        with (
            patch("src.execution.state.state.sqlite3.connect", side_effect=OSError("filesystem error")),
            pytest.raises(StateError, match="Cannot open state database"),
        ):
            asyncio.run(_open_sp(sp))


# ═══════════════════════════════════════════════════════════════════════════════
# T2-3: _configure_pragmas() DatabaseError path (lines 304-305)
# ═══════════════════════════════════════════════════════════════════════════════


class TestConfigurePragmasDatabaseError:
    """Cover DatabaseError catch → delegation to _check_integrity."""

    def test_corrupt_file_triggers_corruption_path(self, tmp_path: Path) -> None:
        """Non-SQLite file triggers DatabaseError in pragmas → corruption recovery."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"this is not a sqlite database at all, just garbage bytes!")

        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        # Should raise StateCorruptionError since there are no backups
        with pytest.raises(StateCorruptionError):
            asyncio.run(_open_sp(sp))


# ═══════════════════════════════════════════════════════════════════════════════
# T2-4: _check_integrity() notifier failure (lines 346-347)
# ═══════════════════════════════════════════════════════════════════════════════


class TestNotifierFailureDuringCorruption:
    """Cover notifier raises → WARNING log, recovery continues."""

    def test_notifier_exception_does_not_prevent_corruption_handling(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Notifier that raises → WARNING, StateCorruptionError still raised."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"corrupt data that is not a sqlite database")

        failing_notifier = MagicMock()
        failing_notifier.notify = MagicMock(side_effect=RuntimeError("Telegram down"))

        ctx = _make_context(tmp_path, notifier=failing_notifier)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        with caplog.at_level(logging.WARNING), pytest.raises(StateCorruptionError):
            asyncio.run(_open_sp(sp))

        assert "Failed to send corruption notification" in caplog.text


# ═══════════════════════════════════════════════════════════════════════════════
# T2-5: _restore_from_backup() and _attempt_backup_restore() failure paths
#        (lines 424-429, 453, 465-476)
# ═══════════════════════════════════════════════════════════════════════════════


class TestBackupRestoreFailurePaths:
    """Cover copy-then-rename failure, verify-copy failure, and temp cleanup."""

    def _create_valid_backup(self, tmp_path: Path) -> None:
        """Helper: create a valid backup file for the paper trading mode."""
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir()
        backup_path = backup_dir / "live_state_paper_20260901_120000.sqlite"
        conn = sqlite3.connect(str(backup_path))
        conn.execute("CREATE TABLE test (id INTEGER)")
        conn.commit()
        conn.close()

    def test_copy_then_rename_failure_falls_through(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Valid backup exists but copy fails → CRITICAL log, StateCorruptionError."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"corrupt garbage not a sqlite db")
        self._create_valid_backup(tmp_path)

        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        with (
            patch("src.execution.state.state.shutil.copy2", side_effect=OSError("disk full")),
            caplog.at_level(logging.CRITICAL),
            pytest.raises(StateCorruptionError),
        ):
            asyncio.run(_open_sp(sp))

        assert "Failed to restore from backup" in caplog.text

    def test_verify_copy_fails_integrity_returns_false(self, tmp_path: Path) -> None:
        """Backup valid, copy succeeds, but copy is corrupted → StateCorruptionError."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"corrupt garbage")
        self._create_valid_backup(tmp_path)

        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        original_copy2 = __import__("shutil").copy2

        def _corrupt_copy(src: str, dst: str) -> None:
            original_copy2(src, dst)
            Path(dst).write_bytes(b"corrupted after copy")

        with (
            patch("src.execution.state.state.shutil.copy2", side_effect=_corrupt_copy),
            pytest.raises(StateCorruptionError),
        ):
            asyncio.run(_open_sp(sp))

    def test_temp_file_cleaned_up_on_restore_failure(self, tmp_path: Path) -> None:
        """When restore fails with OSError, temp file is cleaned up."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"corrupt garbage")
        self._create_valid_backup(tmp_path)

        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        with (
            patch("src.execution.state.state.shutil.copy2", side_effect=OSError("no space left")),
            pytest.raises(StateCorruptionError),
        ):
            asyncio.run(_open_sp(sp))

        temp_path = db_path.with_suffix(".sqlite.tmp")
        assert not temp_path.exists()


# ═══════════════════════════════════════════════════════════════════════════════
# T2-6: _init_audit_db() OSError path (lines 510-517)
# ═══════════════════════════════════════════════════════════════════════════════


class TestInitAuditDbFailure:
    """Cover audit DB init failure → WARNING, audit disabled."""

    def test_audit_db_init_oserror_disables_audit(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """OSError during audit DB init → WARNING, audit_enabled=False."""
        ctx = _make_context(tmp_path, audit_db_name="audit.sqlite")
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        real_connect = sqlite3.connect
        audit_path_str = str(tmp_path / "audit.sqlite")

        def _selective_fail(path: str, **kwargs: Any) -> sqlite3.Connection:
            if path == audit_path_str:
                raise sqlite3.OperationalError("audit disk failure")
            return real_connect(path, **kwargs)

        with (
            patch("src.execution.state.state.sqlite3.connect", side_effect=_selective_fail),
            caplog.at_level(logging.WARNING),
        ):
            asyncio.run(_open_sp(sp))

        assert "Failed to initialize audit DB" in caplog.text
        assert sp._audit_enabled is False

        asyncio.run(_close_sp(sp))


# ═══════════════════════════════════════════════════════════════════════════════
# T2-7: _heartbeat_loop() consecutive failure escalation (lines 608-623)
# ═══════════════════════════════════════════════════════════════════════════════


class TestHeartbeatFailureEscalation:
    """Cover heartbeat consecutive failure WARNING + CRITICAL at 3."""

    def test_three_consecutive_failures_logs_critical(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Three consecutive heartbeat failures → CRITICAL escalation."""

        async def _run() -> None:
            ctx = _make_context(tmp_path, heartbeat_interval_sec=30)
            ledger = VirtualLedger()

            async with StatePersistence(ctx, ledger) as sp:

                def _failing_batch() -> None:
                    raise sqlite3.OperationalError("persistent disk failure")

                sp._heartbeat_batch_persist = _failing_batch  # type: ignore[assignment]

                original_interval = sp._config.storage.heartbeat_interval_sec
                object.__setattr__(sp._config.storage, "heartbeat_interval_sec", 0.01)

                try:
                    sp._heartbeat_task = asyncio.create_task(sp._heartbeat_loop())
                    await asyncio.sleep(0.15)
                    sp._heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await sp._heartbeat_task
                finally:
                    object.__setattr__(sp._config.storage, "heartbeat_interval_sec", original_interval)

                assert sp._consecutive_heartbeat_failures >= 3

        with caplog.at_level(logging.CRITICAL):
            asyncio.run(_run())

        assert "crash recovery data may be stale" in caplog.text


# ═══════════════════════════════════════════════════════════════════════════════
# T2-8: stop_heartbeat() final flush failure (lines 694-695)
# ═══════════════════════════════════════════════════════════════════════════════


class TestStopHeartbeatFinalFlushFailure:
    """Cover final flush failure → WARNING, no raise."""

    def test_final_flush_failure_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """stop_heartbeat() final flush fails → WARNING logged, no exception."""

        async def _run() -> None:
            ctx = _make_context(tmp_path, heartbeat_interval_sec=300)
            ledger = VirtualLedger()

            async with StatePersistence(ctx, ledger) as sp:
                await sp.start_heartbeat()

                with patch.object(
                    sp,
                    "_heartbeat_batch_persist",
                    side_effect=sqlite3.OperationalError("disk error on final flush"),
                ):
                    await sp.stop_heartbeat()

                assert sp._heartbeat_task is None

        with caplog.at_level(logging.WARNING):
            asyncio.run(_run())

        assert "Final heartbeat flush failed" in caplog.text


# ═══════════════════════════════════════════════════════════════════════════════
# T2-9: _row_to_position() PrecisionError and query-side paths
#        (lines 931-938, 969, 1011-1012, 1060-1061)
# ═══════════════════════════════════════════════════════════════════════════════


class TestQueryPrecisionErrorPaths:
    """Cover PrecisionError in _row_to_position, get_all_positions,
    get_position_summary, and get_trades."""

    def test_get_all_positions_skips_inf_row(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Row with Inf in monetary column → PrecisionError → row skipped."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        asyncio.run(_open_sp(sp))

        try:
            pos = _sample_position("strat_a", "AAPL")
            sp.persist_position(pos)

            # Insert a row with Inf quantity — triggers PrecisionError on read
            assert sp._conn is not None
            sp._conn.execute(
                "INSERT OR REPLACE INTO strategy_positions "
                "(strategy_name, symbol, side, quantity, avg_entry_price, "
                "entry_time, last_update_time, perm_id, unrealized_pnl, realized_pnl) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "strat_b",
                    "MSFT",
                    "LONG",
                    float("inf"),
                    100.0,
                    datetime.now(UTC).isoformat(),
                    datetime.now(UTC).isoformat(),
                    99999,
                    0.0,
                    0.0,
                ),
            )
            sp._conn.commit()

            with caplog.at_level(logging.WARNING):
                result = sp.get_all_positions()

            assert "strat_a" in result
            assert "strat_b" not in result
            assert "precision conversion failed" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_position_summary_inf_pnl_fallback(self, tmp_path: Path) -> None:
        """Row with Inf realized_pnl → PrecisionError → Decimal('0') fallback."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        asyncio.run(_open_sp(sp))

        try:
            assert sp._conn is not None
            sp._conn.execute(
                "INSERT OR REPLACE INTO strategy_positions "
                "(strategy_name, symbol, side, quantity, avg_entry_price, "
                "entry_time, last_update_time, perm_id, unrealized_pnl, realized_pnl) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "strat_a",
                    "AAPL",
                    "LONG",
                    100.0,
                    150.0,
                    datetime.now(UTC).isoformat(),
                    datetime.now(UTC).isoformat(),
                    12345,
                    0.0,
                    float("inf"),
                ),
            )
            sp._conn.commit()

            summary = sp.get_position_summary()

            assert summary["position_count"] == 1
            assert summary["per_strategy_realized_pnl"]["strat_a"] == Decimal("0")
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_trades_skips_inf_row(self, tmp_path: Path) -> None:
        """Trade row with Inf in monetary column → PrecisionError → skip."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        asyncio.run(_open_sp(sp))

        try:
            sp.persist_trade(
                strategy_name="strat_a",
                symbol="AAPL",
                trade_time=datetime.now(UTC),
                side="BUY",
                quantity=Decimal("50"),
                fill_price=Decimal("150.00"),
                perm_id=111,
            )

            # Insert a trade with Inf in fill_price — triggers PrecisionError on read
            assert sp._conn is not None
            sp._conn.execute(
                "INSERT INTO strategy_trades "
                "(strategy_name, symbol, trade_time, side, quantity, fill_price, "
                "perm_id, commission, realized_pnl_delta) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "strat_b",
                    "MSFT",
                    datetime.now(UTC).isoformat(),
                    "SELL",
                    50.0,
                    float("inf"),
                    222,
                    0.0,
                    0.0,
                ),
            )
            sp._conn.commit()

            trades = sp.get_trades()

            assert len(trades) == 1
            assert trades[0]["strategy_name"] == "strat_a"
        finally:
            asyncio.run(_close_sp(sp))


# ═══════════════════════════════════════════════════════════════════════════════
# T2-10: _write_incident() failure path (lines 1548-1549)
# ═══════════════════════════════════════════════════════════════════════════════


class TestWriteIncidentFailure:
    """Cover incident journal write failure → WARNING, no raise."""

    def test_write_failure_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """OSError during incident write → WARNING logged, no exception."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        asyncio.run(_open_sp(sp))

        try:
            with (
                patch.object(Path, "write_text", side_effect=OSError("read-only filesystem")),
                caplog.at_level(logging.WARNING),
            ):
                sp._write_incident(
                    event_type="test_failure",
                    details={"test": "value"},
                )

            assert "Failed to write incident journal" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))

    def test_unserializable_details_caught(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Non-JSON-serializable details → TypeError caught → WARNING."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        asyncio.run(_open_sp(sp))

        try:
            with caplog.at_level(logging.WARNING):
                sp._write_incident(
                    event_type="test_failure",
                    details={"bad_value": object()},
                )

            assert "Failed to write incident journal" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))


# ═══════════════════════════════════════════════════════════════════════════════
# Remaining coverage gaps (lines 304-305, 453, 613, 717, 788, 1254-1255)
# ═══════════════════════════════════════════════════════════════════════════════


class TestWalFallbackWarning:
    """Cover lines 304-305: journal_mode != 'wal' → WARNING log."""

    def test_non_wal_journal_mode_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """When PRAGMA journal_mode doesn't return 'wal', a WARNING is logged.

        Uses an in-memory database (which cannot use WAL mode) to naturally
        trigger the fallback path.
        """
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        # Open an in-memory connection — WAL is not supported, so
        # PRAGMA journal_mode=WAL silently falls back to "memory"
        sp._conn = sqlite3.connect(":memory:")

        with caplog.at_level(logging.WARNING):
            sp._configure_pragmas()

        sp._conn.close()
        sp._conn = None

        assert "instead of 'wal'" in caplog.text


class TestRestoreFromBackupVerifyFails:
    """Cover line 453: verify copy integrity check returns non-ok → return False."""

    def test_backup_copy_produces_corrupt_result(self, tmp_path: Path) -> None:
        """When the copied file fails its own integrity check → returns False.

        We call _restore_from_backup() directly with a backup file that is
        valid itself, but mock shutil.copy2 to write garbage to the temp file
        so the verification step returns non-ok.
        """
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)

        # Create a valid backup
        backup_path = tmp_path / "good_backup.sqlite"
        conn = sqlite3.connect(str(backup_path))
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
        conn.close()

        original_copy2 = __import__("shutil").copy2

        def _copy_but_corrupt(src: str, dst: str) -> None:
            # Copy first, then corrupt so the file exists but fails integrity
            original_copy2(src, dst)
            Path(dst).write_bytes(b"corrupt after copy")

        with patch("src.execution.state.state.shutil.copy2", side_effect=_copy_but_corrupt):
            result = sp._restore_from_backup(backup_path)

        assert result is False


class TestHeartbeatSuccessResetCounter:
    """Cover line 613: successful heartbeat resets consecutive failure counter."""

    def test_success_resets_failure_counter(self, tmp_path: Path) -> None:
        """Successful heartbeat persist sets _consecutive_heartbeat_failures to 0."""

        async def _run() -> int:
            ctx = _make_context(tmp_path, heartbeat_interval_sec=30)
            ledger = VirtualLedger()

            async with StatePersistence(ctx, ledger) as sp:
                # Manually set the counter to simulate prior failures
                sp._consecutive_heartbeat_failures = 2

                # Override config for fast iteration
                original_interval = sp._config.storage.heartbeat_interval_sec
                object.__setattr__(sp._config.storage, "heartbeat_interval_sec", 0.01)

                try:
                    sp._heartbeat_task = asyncio.create_task(sp._heartbeat_loop())
                    # Wait for one successful iteration
                    await asyncio.sleep(0.05)
                    sp._heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await sp._heartbeat_task
                finally:
                    object.__setattr__(sp._config.storage, "heartbeat_interval_sec", original_interval)

                return sp._consecutive_heartbeat_failures

        counter = asyncio.run(_run())
        assert counter == 0


class TestCreateBackupConnNone:
    """Cover line 717: create_backup() early return when _conn is None."""

    def test_backup_noop_when_conn_is_none(self, tmp_path: Path) -> None:
        """create_backup() returns silently when _conn is None."""
        ctx = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        # _conn is None (never opened)
        assert sp._conn is None
        sp.create_backup()  # Should not raise


class TestRotateBackupsNeverDeleteOnly:
    """Cover line 788: rotation guard — never delete the only remaining file."""

    def test_rotation_preserves_last_file(self, tmp_path: Path) -> None:
        """With max_backup_count=1 and 2 files, rotation leaves exactly 1."""
        ctx = _make_context(tmp_path, max_backup_count=1)
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        asyncio.run(_open_sp(sp))

        try:
            backup_dir = tmp_path / "backups"
            backup_dir.mkdir(exist_ok=True)

            # Create 2 backup files manually
            for ts in ["20260901_100000", "20260901_100001"]:
                path = backup_dir / f"live_state_paper_{ts}.sqlite"
                c = sqlite3.connect(str(path))
                c.execute("CREATE TABLE t (id INTEGER)")
                c.commit()
                c.close()

            # Rotate — should delete 1, keep 1 (max_backup_count=1)
            sp._rotate_backups(backup_dir)

            remaining = list(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(remaining) == 1
            # The newest should survive
            assert "100001" in remaining[0].name
        finally:
            asyncio.run(_close_sp(sp))


class TestAuditTransitionWriteFailure:
    """Cover lines 1254-1255: _write_audit_transition failure → WARNING."""

    def test_audit_write_failure_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Audit DB write failure → WARNING logged, primary transition unaffected."""
        ctx = _make_context(tmp_path, audit_db_name="audit.sqlite")
        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        asyncio.run(_open_sp(sp))

        try:
            sp.register_strategy("test_strat", "discovered")

            # Make the audit DB connection fail
            with (
                patch(
                    "src.execution.state.state.sqlite3.connect",
                    side_effect=sqlite3.OperationalError("audit disk dead"),
                ),
                caplog.at_level(logging.WARNING),
            ):
                sp.transition_state("test_strat", "validated", reason="test")

            assert "Failed to write audit transition" in caplog.text
            # Primary transition should still have succeeded
            assert sp.get_state("test_strat") == "validated"
        finally:
            asyncio.run(_close_sp(sp))


# ═══════════════════════════════════════════════════════════════════════════════
# What the operator is told
# ═══════════════════════════════════════════════════════════════════════════════


def _alerted(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str | None]]:
    return [(found[0], found[1]) for record in caplog.records if (found := alert_of(record)) is not None]


@pytest.mark.parametrize(
    ("state", "runs", "told"),
    [
        ("paused", True, "strategy_paused"),
        ("disabled", False, "strategy_not_started"),
        ("isolated", False, "strategy_not_started"),
    ],
)
def test_a_strategy_that_stays_stopped_at_a_start_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, state: str, runs: bool, told: str
) -> None:
    async def _run() -> None:
        async with StatePersistence(_make_context(tmp_path), VirtualLedger()) as sp:
            assert sp.activate_strategy("trend") is True
            sp.transition_state("trend", state, reason="drift")
            caplog.clear()

            assert sp.activate_strategy("trend") is runs

    asyncio.run(_run())

    assert _alerted(caplog) == [(told, "trend")]


def test_a_start_after_a_normal_shutdown_is_not_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def _run() -> None:
        async with StatePersistence(_make_context(tmp_path), VirtualLedger()) as sp:
            sp.activate_strategy("trend")
            sp.transition_state("trend", "paused", reason=SHUTDOWN_PAUSE_REASON)

            assert sp.activate_strategy("trend") is True

    asyncio.run(_run())

    assert _alerted(caplog) == []


def test_a_fill_that_cannot_be_saved_is_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def _run() -> None:
        async with StatePersistence(_make_context(tmp_path), VirtualLedger()) as sp:
            sp._check_conn().execute("DROP TABLE strategy_trades")

            sp.persist_fill(
                _sample_position(),
                trade_time=datetime.now(UTC),
                side="BUY",
                fill_qty=Decimal(1),
                fill_price=Decimal(150),
                perm_id=1,
            )

    asyncio.run(_run())

    assert _alerted(caplog) == [("records_failed", "test_strat")]


def test_a_heartbeat_that_keeps_failing_is_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def _run() -> None:
        async with StatePersistence(_make_context(tmp_path, heartbeat_interval_sec=30), VirtualLedger()) as sp:

            def failing() -> None:
                raise sqlite3.OperationalError("disk failure")

            sp._heartbeat_batch_persist = failing  # type: ignore[method-assign]
            object.__setattr__(sp._config.storage, "heartbeat_interval_sec", 0.01)
            task = asyncio.create_task(sp._heartbeat_loop())
            async with asyncio.timeout(5):
                while not _alerted(caplog):
                    await asyncio.sleep(0.01)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            object.__setattr__(sp._config.storage, "heartbeat_interval_sec", 30)

    asyncio.run(_run())

    assert set(_alerted(caplog)) == {("records_failed", None)}


def test_a_damaged_database_is_reported(tmp_path: Path) -> None:
    notifier = MagicMock()
    context = _make_context(tmp_path, notifier=notifier)
    (tmp_path / "live_state.sqlite").write_bytes(b"CORRUPT " * 100)

    with pytest.raises(StateCorruptionError):
        asyncio.run(StatePersistence(context, VirtualLedger()).__aenter__())

    severity, event, message = notifier.notify.call_args.args
    assert (severity, event) == ("CRITICAL", "records_failed")
    assert "integrity check failed" in message
