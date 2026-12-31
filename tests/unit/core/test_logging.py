"""Unit tests for src/core/logging.py.

Tests cover:
- StructuredJSONFormatter output validity and field correctness
- configure_logging() fail-fast input validation via ConfigurationError
- Directory creation and write-access verification
- Idempotent handler reset
- TimedRotatingFileHandler creation for the file of the given name
- DEV_MODE stderr handler toggle
- One log file for each process
"""

import json
import logging
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from src.core import logging as core_logging
from src.core.errors import ConfigurationError
from src.core.file_lock import FileLock
from src.core.logging import StructuredJSONFormatter, configure_logging


# ─── StructuredJSONFormatter Tests ───────────────────────────────────────────


class TestStructuredJSONFormatter:
    """Tests for StructuredJSONFormatter output."""

    def _make_record(
        self,
        msg: str = "test message",
        level: int = logging.INFO,
        domain: str | None = None,
        exc_info: tuple | None = None,
    ) -> logging.LogRecord:
        """Create a LogRecord for testing."""
        record = logging.LogRecord(
            name="test.module",
            level=level,
            pathname="test_logging.py",
            lineno=42,
            msg=msg,
            args=(),
            exc_info=exc_info,
        )
        if domain is not None:
            record.domain = domain
        return record

    def test_produces_valid_json(self):
        """Formatter output must be parseable JSON."""
        formatter = StructuredJSONFormatter()
        record = self._make_record()
        output = formatter.format(record)
        parsed = json.loads(output)
        assert isinstance(parsed, dict)

    def test_contains_all_required_fields(self):
        """Output JSON must contain exactly the required keys."""
        formatter = StructuredJSONFormatter()
        record = self._make_record()
        output = formatter.format(record)
        parsed = json.loads(output)
        required_keys = {"timestamp", "level", "domain", "module", "function", "line", "message"}
        assert required_keys.issubset(parsed.keys())

    def test_default_domain_is_system_core(self):
        """When no domain extra is provided, default to '[SYSTEM.CORE]'."""
        formatter = StructuredJSONFormatter()
        record = self._make_record()
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["domain"] == "[SYSTEM.CORE]"

    def test_custom_domain_from_extra(self):
        """When domain extra is provided, use that value."""
        formatter = StructuredJSONFormatter()
        record = self._make_record(domain="[ORDER.MGMT]")
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["domain"] == "[ORDER.MGMT]"

    def test_level_field_matches_record(self):
        """Level field must match the log record's level name."""
        formatter = StructuredJSONFormatter()
        record = self._make_record(level=logging.WARNING)
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["level"] == "WARNING"

    def test_message_field_contains_message(self):
        """Message field must contain the formatted message."""
        formatter = StructuredJSONFormatter()
        record = self._make_record(msg="hello world")
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["message"] == "hello world"

    def test_line_field_is_integer(self):
        """Line field must be an integer."""
        formatter = StructuredJSONFormatter()
        record = self._make_record()
        output = formatter.format(record)
        parsed = json.loads(output)
        assert isinstance(parsed["line"], int)
        assert parsed["line"] == 42

    def test_timestamp_is_iso_format(self):
        """Timestamp must be ISO 8601 format with UTC timezone."""
        formatter = StructuredJSONFormatter()
        record = self._make_record()
        output = formatter.format(record)
        parsed = json.loads(output)
        # ISO 8601 UTC ends with +00:00
        assert "+00:00" in parsed["timestamp"]

    def test_exception_field_included_when_exc_info_set(self):
        """Exception field must be present when exc_info is set."""
        formatter = StructuredJSONFormatter()
        try:
            raise ValueError("test error")
        except ValueError:
            import sys

            exc_info = sys.exc_info()
            record = self._make_record(exc_info=exc_info)
            output = formatter.format(record)
            parsed = json.loads(output)
            assert "exception" in parsed
            assert "ValueError" in parsed["exception"]
            assert "test error" in parsed["exception"]

    def test_no_exception_field_when_no_exc_info(self):
        """Exception field must NOT be present when exc_info is None."""
        formatter = StructuredJSONFormatter()
        record = self._make_record()
        output = formatter.format(record)
        parsed = json.loads(output)
        assert "exception" not in parsed


# ─── configure_logging() Input Validation Tests ──────────────────────────────


class TestConfigureLoggingValidation:
    """Tests for configure_logging() fail-fast input validation."""

    def test_invalid_level_raises_configuration_error(self, tmp_log_dir: Path):
        """Invalid log level must raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match="Invalid log level"):
            configure_logging(tmp_log_dir, "TRACE", 50, 90, name="test")

    def test_invalid_level_verbose_raises_configuration_error(self, tmp_log_dir: Path):
        """Another invalid level string must raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match="Invalid log level"):
            configure_logging(tmp_log_dir, "VERBOSE", 50, 90, name="test")

    def test_max_mb_zero_raises_configuration_error(self, tmp_log_dir: Path):
        """max_mb=0 is below minimum (1), must raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match="max_mb must be between"):
            configure_logging(tmp_log_dir, "INFO", 0, 90, name="test")

    def test_max_mb_1001_raises_configuration_error(self, tmp_log_dir: Path):
        """max_mb=1001 exceeds maximum (1000), must raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match="max_mb must be between"):
            configure_logging(tmp_log_dir, "INFO", 1001, 90, name="test")

    def test_retention_days_zero_raises_configuration_error(self, tmp_log_dir: Path):
        """retention_days=0 is below minimum (1), must raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match="retention_days must be between"):
            configure_logging(tmp_log_dir, "INFO", 50, 0, name="test")

    def test_retention_days_366_raises_configuration_error(self, tmp_log_dir: Path):
        """retention_days=366 exceeds maximum (365), must raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match="retention_days must be between"):
            configure_logging(tmp_log_dir, "INFO", 50, 366, name="test")


# ─── configure_logging() Directory & Write Access Tests ──────────────────────


class TestConfigureLoggingDirectory:
    """Tests for directory creation and write-access verification."""

    def test_creates_log_directory_if_missing(self, tmp_path: Path):
        """configure_logging() must create the log directory if it doesn't exist."""
        log_dir = tmp_path / "new_logs" / "nested"
        assert not log_dir.exists()
        configure_logging(log_dir, "INFO", 50, 90, name="test")
        assert log_dir.exists()

    def test_raises_configuration_error_on_unwritable_directory(self, tmp_path: Path):
        """Must raise ConfigurationError when directory is not writable."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        # Patch Path.touch to simulate write failure
        with (
            patch.object(Path, "touch", side_effect=PermissionError("denied")),
            pytest.raises(ConfigurationError, match="not writable"),
        ):
            configure_logging(log_dir, "INFO", 50, 90, name="test")

    def test_write_access_verification_uses_pid_file(self, tmp_path: Path):
        """Write-access check must use .write_test_{pid} file pattern."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        # Track touch calls
        original_touch = Path.touch
        touched_files: list[Path] = []

        def tracking_touch(self, *args, **kwargs):
            touched_files.append(self)
            return original_touch(self, *args, **kwargs)

        with patch.object(Path, "touch", tracking_touch):
            configure_logging(log_dir, "INFO", 50, 90, name="test")

        pid = os.getpid()
        expected_name = f".write_test_{pid}"
        assert any(expected_name in str(f) for f in touched_files)


# ─── configure_logging() Handler Management Tests ────────────────────────────


class TestConfigureLoggingHandlers:
    """Tests for handler setup and idempotent reconfiguration."""

    def test_removes_existing_handlers_idempotent(self, tmp_log_dir: Path):
        """Calling configure_logging() twice must not accumulate handlers."""
        configure_logging(tmp_log_dir, "INFO", 50, 90, name="test")
        configure_logging(tmp_log_dir, "INFO", 50, 90, name="test")
        root = logging.getLogger()
        # Should have exactly 1 file handler (no duplicates)
        assert len(root.handlers) == 1

    def test_creates_file_handler_with_the_given_name(self, tmp_log_dir: Path):
        """Must create a TimedRotatingFileHandler writing to {name}.jsonl."""
        configure_logging(tmp_log_dir, "INFO", 50, 90, name="test")
        root = logging.getLogger()
        file_handlers = [h for h in root.handlers if isinstance(h, logging.handlers.TimedRotatingFileHandler)]
        assert len(file_handlers) == 1
        assert "test.jsonl" in str(file_handlers[0].baseFilename)

    def test_dev_mode_adds_stderr_handler(self, tmp_log_dir: Path):
        """DEV_MODE=true must add a StreamHandler to stderr."""
        with patch.dict(os.environ, {"DEV_MODE": "true"}):
            configure_logging(tmp_log_dir, "INFO", 50, 90, name="test")
        root = logging.getLogger()
        stream_handlers = [
            h
            for h in root.handlers
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.handlers.TimedRotatingFileHandler)
        ]
        assert len(stream_handlers) == 1

    def test_no_dev_mode_no_stderr_handler(self, tmp_log_dir: Path):
        """Without DEV_MODE, no StreamHandler should be added."""
        with patch.dict(os.environ, {"DEV_MODE": ""}, clear=False):
            configure_logging(tmp_log_dir, "INFO", 50, 90, name="test")
        root = logging.getLogger()
        stream_handlers = [
            h
            for h in root.handlers
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.handlers.TimedRotatingFileHandler)
        ]
        assert len(stream_handlers) == 0

    def test_sets_root_logger_level(self, tmp_log_dir: Path):
        """Root logger level must match the configured level."""
        configure_logging(tmp_log_dir, "DEBUG", 50, 90, name="test")
        root = logging.getLogger()
        assert root.level == logging.DEBUG

    def test_level_case_insensitive(self, tmp_log_dir: Path):
        """Level parameter must be case-insensitive."""
        configure_logging(tmp_log_dir, "warning", 50, 90, name="test")
        root = logging.getLogger()
        assert root.level == logging.WARNING


# ─── One log file for each process ───────────────────────────────────────────


class TestLogFileForEachProcess:
    """Windows cannot rename a log at midnight that a second process has open."""

    def test_second_process_with_the_same_name_is_refused(self, tmp_log_dir: Path):
        tmp_log_dir.mkdir(exist_ok=True)
        with (
            FileLock(tmp_log_dir / ".live_paper.lock"),
            pytest.raises(ConfigurationError, match="already running"),
        ):
            configure_logging(tmp_log_dir, "INFO", 50, 90, name="live_paper")

    def test_shared_name_gets_a_number(self, tmp_log_dir: Path):
        tmp_log_dir.mkdir(exist_ok=True)
        with FileLock(tmp_log_dir / ".research.lock"), FileLock(tmp_log_dir / ".research-2.lock"):
            configure_logging(tmp_log_dir, "INFO", 50, 90, name="research", shared_name=True)
        logging.getLogger("test").info("hello")
        assert "hello" in (tmp_log_dir / "research-3.jsonl").read_text(encoding="utf-8")
        assert not (tmp_log_dir / "research.jsonl").exists()

    def test_different_names_run_side_by_side(self, tmp_log_dir: Path):
        tmp_log_dir.mkdir(exist_ok=True)
        with FileLock(tmp_log_dir / ".live_paper.lock"):
            configure_logging(tmp_log_dir, "INFO", 50, 90, name="live_live")
        assert (tmp_log_dir / "live_live.jsonl").exists()


class TestWaitForTheLogOfAnEndingProcess:
    """A restart must not fail because the old process has not given its log back yet."""

    def test_the_name_is_taken_over_once_the_old_process_lets_go(self, tmp_log_dir: Path):
        tmp_log_dir.mkdir(exist_ok=True)
        old = FileLock(tmp_log_dir / ".live_paper.lock")
        assert old.acquire(0.0)
        timer = threading.Timer(0.2, old.release)
        timer.start()
        try:
            configure_logging(tmp_log_dir, "INFO", 50, 90, name="live_paper")
        finally:
            timer.join()
        assert (tmp_log_dir / "live_paper.jsonl").exists()

    def test_it_gives_up_after_the_wait(self, tmp_log_dir: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(core_logging, "_LAST_OWNER_ENDS_SECONDS", 0.05)
        tmp_log_dir.mkdir(exist_ok=True)
        with FileLock(tmp_log_dir / ".live_paper.lock"), pytest.raises(ConfigurationError, match="already running"):
            configure_logging(tmp_log_dir, "INFO", 50, 90, name="live_paper")
