# Feature: virtual-ledger-state-persistence
# Task 17.3: Unit tests for backup
# Task 17.4: Unit tests for corruption recovery
"""Unit tests for StatePersistence backup and corruption recovery.

Tests verify:
  - ``create_backup()`` creates a file with correct filename pattern.
  - Backup file is standalone valid SQLite (integrity check ok).
  - Same-second dedup: second call within same second → no new file.
  - Rotation: deletes oldest exceeding ``max_backup_count``.
  - Rotation never deletes the only remaining file.
  - Disk full / permission error on backup: WARNING, no raise.
  - Old file delete failure: WARNING, retry next cycle.
  - Backup directory created if absent.
  - Corrupt DB with valid backup: backup restored, tables intact.
  - Corrupt DB with all backups corrupt: ``StateCorruptionError``, incident written.
  - Corrupt DB with no backups: ``StateCorruptionError``, incident written.
  - Multiple backups, newest corrupt, second-newest valid: correct one restored.
  - Optional notifier called on corruption. notifier=None: no error.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import StateCorruptionError
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger
from src.execution.state.state import StatePersistence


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
) -> LiveContext:
    """Create a LiveContext with tmp_path-based DB paths for testing."""
    config_data: dict[str, Any] = {"storage": {"max_backup_count": max_backup_count}}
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


async def _open_sp(sp: StatePersistence) -> StatePersistence:
    """Enter the async context manager."""
    await sp.__aenter__()
    return sp


async def _close_sp(sp: StatePersistence) -> None:
    """Exit the async context manager."""
    await sp.__aexit__(None, None, None)


# ══════════════════════════════════════════════════════════════════════════════
# create_backup() tests — Task 17.3
# ══════════════════════════════════════════════════════════════════════════════


class TestCreateBackup:
    """Tests for StatePersistence.create_backup()."""

    def test_creates_file_in_backups_directory(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.create_backup()
            backup_dir = tmp_path / "backups"
            assert backup_dir.is_dir()
            files = list(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(files) == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_backup_filename_matches_pattern(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.create_backup()
            backup_dir = tmp_path / "backups"
            files = list(backup_dir.glob("live_state_paper_*.sqlite"))
            name = files[0].name
            assert name.startswith("live_state_paper_")
            assert name.endswith(".sqlite")
            # Timestamp part: YYYYMMDD_HHMMSS (15 chars)
            ts_part = name[len("live_state_paper_") : -len(".sqlite")]
            assert len(ts_part) == 15  # YYYYMMDD_HHMMSS
        finally:
            asyncio.run(_close_sp(sp))

    def test_backup_is_standalone_valid_sqlite(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Insert some data before backup
            sp.register_strategy("test_strat")
            sp.create_backup()

            backup_dir = tmp_path / "backups"
            files = list(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(files) == 1

            # Open independently and verify
            conn = sqlite3.connect(str(files[0]))
            try:
                result = conn.execute("PRAGMA integrity_check").fetchone()
                assert result is not None
                assert result[0] == "ok"
                # Tables should be queryable
                tables = {
                    row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                assert "strategy_state" in tables
                assert "strategy_positions" in tables
            finally:
                conn.close()
        finally:
            asyncio.run(_close_sp(sp))

    def test_same_second_skip(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.create_backup()
            sp.create_backup()  # Same second — should skip
            backup_dir = tmp_path / "backups"
            files = list(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(files) == 1  # Only one file
        finally:
            asyncio.run(_close_sp(sp))

    def test_rotation_keeps_max_count(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path, max_backup_count=3)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Create 5 backups with distinct timestamps
            for i in range(5):
                sp._last_backup_second = ""  # Reset dedup guard
                # Manually set different timestamps by patching
                ts = f"20240615_1400{i:02d}"
                backup_dir = tmp_path / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                backup_path = backup_dir / f"live_state_paper_{ts}.sqlite"
                dest_conn = sqlite3.connect(str(backup_path))
                try:
                    assert sp._conn is not None
                    sp._conn.backup(dest_conn)
                finally:
                    dest_conn.close()

            # Now trigger rotation
            sp._rotate_backups(backup_dir)

            files = list(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(files) == 3  # max_backup_count
        finally:
            asyncio.run(_close_sp(sp))

    def test_rotation_never_deletes_only_file(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path, max_backup_count=1)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.create_backup()
            backup_dir = tmp_path / "backups"
            files = list(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(files) == 1  # Single file survives even at max_count=1
        finally:
            asyncio.run(_close_sp(sp))

    def test_rotation_with_max_count_1_keeps_newest(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path, max_backup_count=1)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            backup_dir = tmp_path / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)

            # Create 3 files manually with distinct timestamps
            for i in range(3):
                ts = f"20240615_1400{i:02d}"
                path = backup_dir / f"live_state_paper_{ts}.sqlite"
                dest = sqlite3.connect(str(path))
                try:
                    assert sp._conn is not None
                    sp._conn.backup(dest)
                finally:
                    dest.close()

            sp._rotate_backups(backup_dir)
            files = sorted(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(files) == 1
            # The newest should survive
            assert "140002" in files[0].name
        finally:
            asyncio.run(_close_sp(sp))

    def test_backup_failure_logs_warning_no_raise(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Close connection to force backup failure
            assert sp._conn is not None
            real_conn = sp._conn
            sp._conn = MagicMock()
            sp._conn.backup = MagicMock(side_effect=sqlite3.OperationalError("disk full"))

            with caplog.at_level("WARNING"):
                sp.create_backup()  # Should NOT raise

            assert "Backup failed" in caplog.text

            # Restore real connection for cleanup
            sp._conn = real_conn
        finally:
            asyncio.run(_close_sp(sp))

    def test_backup_directory_created_if_absent(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            backup_dir = tmp_path / "backups"
            assert not backup_dir.exists()
            sp.create_backup()
            assert backup_dir.is_dir()
        finally:
            asyncio.run(_close_sp(sp))

    def test_delete_failure_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Old file delete failure → WARNING, trading continues."""
        context = _make_context(tmp_path, max_backup_count=1)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            backup_dir = tmp_path / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)

            # Create 2 files
            for i in range(2):
                ts = f"20240615_1400{i:02d}"
                path = backup_dir / f"live_state_paper_{ts}.sqlite"
                dest = sqlite3.connect(str(path))
                try:
                    assert sp._conn is not None
                    sp._conn.backup(dest)
                finally:
                    dest.close()

            # Patch unlink to fail
            with caplog.at_level("WARNING"), patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                sp._rotate_backups(backup_dir)

            assert "Failed to delete old backup" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Corruption recovery tests — Task 17.4
# ══════════════════════════════════════════════════════════════════════════════


class TestCorruptionRecovery:
    """Tests for corruption recovery in __aenter__()."""

    def test_clean_database_proceeds_normally(self, tmp_path: Path) -> None:
        """Non-corrupt DB: integrity check ok → proceed."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            result = sp._conn.execute("PRAGMA integrity_check").fetchone()
            assert result[0] == "ok"
        finally:
            asyncio.run(_close_sp(sp))

    def test_corrupt_with_valid_backup_restores(self, tmp_path: Path) -> None:
        """Corrupt primary + valid backup → backup restored, tables intact."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()

        # Step 1: Create a valid DB with data
        sp1 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp1))
        sp1.register_strategy("surviving_strat")
        sp1.create_backup()
        asyncio.run(_close_sp(sp1))

        # Step 2: Corrupt the primary DB
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT DATA " * 100)

        # Step 3: Re-open — should restore from backup
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp2))
        try:
            assert sp2._conn is not None
            # Data from backup should be present
            row = sp2._conn.execute(
                "SELECT strategy_name FROM strategy_state WHERE strategy_name = 'surviving_strat'"
            ).fetchone()
            assert row is not None
        finally:
            asyncio.run(_close_sp(sp2))

    def test_corrupt_with_all_backups_corrupt_raises(self, tmp_path: Path) -> None:
        """Corrupt primary + all backups corrupt → StateCorruptionError + incident."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()

        # Create a valid DB, then backup, then corrupt both
        sp1 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp1))
        sp1.create_backup()
        asyncio.run(_close_sp(sp1))

        # Corrupt the primary
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT " * 100)

        # Corrupt the backup
        backup_dir = tmp_path / "backups"
        for f in backup_dir.glob("*.sqlite"):
            f.write_bytes(b"ALSO CORRUPT " * 100)

        sp2 = StatePersistence(context, ledger)
        with pytest.raises(StateCorruptionError):
            asyncio.run(sp2.__aenter__())

        if sp2._conn is not None:
            sp2._conn.close()
            sp2._conn = None

    def test_corrupt_with_no_backups_raises(self, tmp_path: Path) -> None:
        """Corrupt primary + no backups directory → StateCorruptionError."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT " * 100)

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        with pytest.raises(StateCorruptionError):
            asyncio.run(sp.__aenter__())

        if sp._conn is not None:
            sp._conn.close()
            sp._conn = None

    def test_corrupt_with_empty_backups_raises(self, tmp_path: Path) -> None:
        """Corrupt primary + empty backups directory → StateCorruptionError."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT " * 100)
        (tmp_path / "backups").mkdir()

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        with pytest.raises(StateCorruptionError):
            asyncio.run(sp.__aenter__())

        if sp._conn is not None:
            sp._conn.close()
            sp._conn = None

    def test_newest_corrupt_second_newest_valid_restores(self, tmp_path: Path) -> None:
        """Two backups: newest corrupt, second valid → second restored."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()

        # Create valid DB and first backup
        sp1 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp1))
        sp1.register_strategy("old_strat")
        # Create the "old" backup manually
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        old_backup = backup_dir / "live_state_paper_20240615_140000.sqlite"
        dest = sqlite3.connect(str(old_backup))
        try:
            assert sp1._conn is not None
            sp1._conn.backup(dest)
        finally:
            dest.close()

        # Create a "newer" backup that we'll corrupt
        new_backup = backup_dir / "live_state_paper_20240615_140001.sqlite"
        dest2 = sqlite3.connect(str(new_backup))
        try:
            sp1._conn.backup(dest2)
        finally:
            dest2.close()
        asyncio.run(_close_sp(sp1))

        # Corrupt the newer backup
        new_backup.write_bytes(b"CORRUPT NEWER " * 100)

        # Corrupt the primary
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT PRIMARY " * 100)

        # Re-open — should skip corrupt newer, restore from valid older
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp2))
        try:
            assert sp2._conn is not None
            row = sp2._conn.execute(
                "SELECT strategy_name FROM strategy_state WHERE strategy_name = 'old_strat'"
            ).fetchone()
            assert row is not None
        finally:
            asyncio.run(_close_sp(sp2))

    def test_notifier_called_on_corruption(self, tmp_path: Path) -> None:
        """Optional notifier receives CRITICAL message on corruption."""
        mock_notifier = MagicMock()
        context = _make_context(tmp_path, notifier=mock_notifier)
        ledger = VirtualLedger()

        # Create valid DB + backup for recovery
        sp1 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp1))
        sp1.create_backup()
        asyncio.run(_close_sp(sp1))

        # Corrupt primary
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT " * 100)

        # Re-open — should call notifier
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp2))
        try:
            mock_notifier.notify.assert_called_once()
            call_arg = mock_notifier.notify.call_args[0][0]
            assert "CRITICAL" in call_arg
        finally:
            asyncio.run(_close_sp(sp2))

    def test_notifier_none_no_error(self, tmp_path: Path) -> None:
        """notifier=None on corruption → no error (already tested by other corrupt tests)."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT " * 100)

        context = _make_context(tmp_path, notifier=None)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        # No notifier, no backups → raises but doesn't crash on notifier access
        with pytest.raises(StateCorruptionError):
            asyncio.run(sp.__aenter__())

        if sp._conn is not None:
            sp._conn.close()
            sp._conn = None

    def test_incident_journal_written_on_no_recovery(self, tmp_path: Path) -> None:
        """No valid backup → incident JSON written to logs/incidents/."""
        db_path = tmp_path / "live_state.sqlite"
        db_path.write_bytes(b"CORRUPT " * 100)

        # Use a custom config with log_dir pointing to tmp_path to avoid writing to ./logs
        config = SystemConfig(storage={"log_dir": str(tmp_path / "logs")})
        mock_queue: Any = MagicMock()
        mock_queue.sync_q = MagicMock()
        mock_queue.async_q = MagicMock()
        context = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=RequestIdDispenser(start_id=1000),
            state_db_path=db_path,
            audit_db_path=None,
        )
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        with pytest.raises(StateCorruptionError):
            asyncio.run(sp.__aenter__())

        if sp._conn is not None:
            sp._conn.close()
            sp._conn = None

        # Check incident directory
        incidents_dir = tmp_path / "logs" / "incidents"
        assert incidents_dir.is_dir()
        incident_files = list(incidents_dir.glob("*state_db_corruption*"))
        assert len(incident_files) >= 1
