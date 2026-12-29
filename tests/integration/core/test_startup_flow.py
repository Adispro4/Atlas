"""Integration tests for the complete startup sequence.

Tests the full flow: .env -> config.yaml -> load_and_validate_config()
-> configure_logging() -> verify logging -> verify audit DB.

Requirement Trace: Req 1.1-1.12, 2.1-2.9, 3.1-3.6, NFR-5, NFR-6
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
from typing import TYPE_CHECKING

import pytest
import yaml

from src.core import configure_logging, load_and_validate_config
from src.core.config import SystemConfig
from src.core.errors import ConfigurationError


if TYPE_CHECKING:
    from pathlib import Path


# ─── Helpers ─────────────────────────────────────────────────────────────────

_VALID_CONFIG_DATA: dict = {
    "ibkr": {
        "host": "127.0.0.1",
        "port": 7497,
        "client_id_live": 1,
        "client_id_paper": 2,
        "heartbeat_timeout_sec": 10,
        "outbound_msg_rate_limit": 50,
        "trading_mode": "paper",
    },
    "storage": {
        "historical_data_path": "./data/historical",
        "strategy_registry_db": "./research/strategy_registry.sqlite",
        "live_state_db": "./data/live_state.sqlite",
        "audit_db": "./data/audit.sqlite",
        "log_dir": "./logs",
    },
    "risk": {
        "kill_switch_max_drawdown_pct": 5.0,
        "drawdown_reference": "high_water_mark",
        "daily_drawdown_reference": "session_start",
        "max_position_size_usd": 50000,
        "daily_loss_limit_usd": 10000,
        "per_strategy_max_notional_usd": 25000,
        "per_strategy_max_contracts": 100,
        "concentration_limit_pct": 30.0,
        "margin_excess_liquidity_floor_usd": 5000,
        "gap_scenario_action": "flatten_and_halt",
        "reconciliation_policy": "halt_and_alert",
    },
    "capital": {
        "allocation_model": "weighted",
        "strategy_weights": {},
        "reservation_mode": "hard",
    },
    "backtest": {
        "default_slippage_bps": 2,
        "transaction_cost_model": "tiered",
        "oos_split_ratio": 0.3,
        "data_split_method": "temporal",
        "transaction_costs": {},
    },
    "llm": {
        "provider": "generic",
        "model": "",
        "api_key_env_var": "LLM_API_KEY",
        "max_refinement_iterations": 3,
    },
    "strategy": {
        "computation_time_budget_ms": 100,
        "budget_violation_warn_threshold": 1,
        "budget_violation_disable_threshold": 3,
    },
    "drift": {
        "rolling_window_days": 30,
        "evaluation_frequency": "end_of_session",
        "sigma_warn": 1.5,
        "sigma_pause": 2.0,
        "sigma_flatten": 3.0,
    },
    "logging": {
        "level": "INFO",
        "retention_days": 90,
        "rotate_max_mb": 50,
    },
    "notifications": {
        "telegram_bot_token_env_var": "TELEGRAM_BOT_TOKEN",
        "telegram_chat_id": "",
        "critical_events": [],
    },
    "shutdown": {
        "mode": "full",
        "leave_orders_on_exchange": True,
    },
    "execution": {
        "lifecycle_policy": "market_close",
        "time_bound_default_seconds": 30,
    },
    "data": {
        "base_bar_interval": "5 mins",
        "aggregation_targets": [],
    },
}


# ─── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def reset_root_logger():
    """Capture root logger handlers before test and restore them after.

    Closes and removes all handlers to prevent TimedRotatingFileHandler
    from holding file locks between tests (important on Windows).
    """
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    original_level = root.level

    yield

    # Teardown: close and remove all handlers added during the test
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()

    # Restore original handlers and level
    for handler in original_handlers:
        root.addHandler(handler)
    root.setLevel(original_level)


@pytest.fixture
def valid_config_file(tmp_path: Path) -> Path:
    """Write a complete valid config.yaml to tmp_path and return the path.

    Self-contained fixture — does not rely on conftest to keep the
    integration test fully independent.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump(_VALID_CONFIG_DATA, default_flow_style=False), encoding="utf-8")
    return config_path


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    """Return tmp_path / 'logs' without pre-creating it.

    configure_logging() is responsible for creating the directory.
    """
    return tmp_path / "logs"


# ─── Happy Path ───────────────────────────────────────────────────────────────


def test_full_startup_sequence_happy_path(
    tmp_path: Path,
    valid_config_file: Path,
    log_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_root_logger,
):
    """Full startup: .env → config → logging → audit DB → log output."""
    # Write a .env file and change CWD so dotenv picks it up
    env_file = tmp_path / ".env"
    env_file.write_text("TEST_VAR=hello\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFIG_PATH", raising=False)

    # 1. Load and validate config
    config = load_and_validate_config(valid_config_file)

    # 2. Assert it's a SystemConfig with expected values
    assert isinstance(config, SystemConfig)
    assert config.ibkr.port == 7497
    assert config.ibkr.trading_mode == "paper"

    # 3. Configure logging with audit DB
    audit_path = tmp_path / "audit.sqlite"
    conn = configure_logging(log_dir, "INFO", 50, 90, audit_db_path=audit_path)

    # 4. Assert audit connection returned
    assert isinstance(conn, sqlite3.Connection)

    # 5. Assert log file created
    assert (log_dir / "system.jsonl").exists()

    # 6. Emit a test log message
    logging.getLogger("integration.test").info("startup ok", extra={"domain": "[SYSTEM.CORE]"})

    # 7. Flush handlers so the message is written to disk
    for handler in logging.getLogger().handlers:
        handler.flush()

    # 8. Assert log file is non-empty
    assert (log_dir / "system.jsonl").stat().st_size > 0

    # 9. Verify signal_audit table exists in audit DB
    cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='signal_audit'")
    assert cursor.fetchone() is not None

    conn.close()


# ─── Idempotency ──────────────────────────────────────────────────────────────


def test_configure_logging_is_idempotent(
    log_dir: Path,
    reset_root_logger,
):
    """Calling configure_logging() twice must not duplicate handlers."""
    configure_logging(log_dir, "INFO", 50, 90)
    configure_logging(log_dir, "INFO", 50, 90)

    root = logging.getLogger()
    # After second call, root logger should have exactly 1 handler (the file handler)
    assert len(root.handlers) == 1
    assert (log_dir / "system.jsonl").exists()


# ─── Failure: Missing Config ──────────────────────────────────────────────────


def test_missing_config_triggers_sys_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """load_and_validate_config() must call sys.exit(1) for missing file."""
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    config_path = tmp_path / "nonexistent_config.yaml"

    with pytest.raises(SystemExit) as exc_info:
        load_and_validate_config(config_path)

    assert exc_info.value.code == 1


# ─── Failure: Malformed YAML ──────────────────────────────────────────────────


def test_malformed_yaml_triggers_sys_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """load_and_validate_config() must call sys.exit(1) for invalid YAML."""
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(": invalid: yaml: [unclosed", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        load_and_validate_config(bad_yaml)

    assert exc_info.value.code == 1


# ─── Failure: Invalid Config (Pydantic) ──────────────────────────────────────


def test_invalid_config_triggers_sys_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """load_and_validate_config() must call sys.exit(1) for invalid port."""
    monkeypatch.delenv("CONFIG_PATH", raising=False)

    # Build config with invalid port (below ge=1)
    invalid_data = dict(_VALID_CONFIG_DATA)
    invalid_data["ibkr"] = dict(_VALID_CONFIG_DATA["ibkr"])
    invalid_data["ibkr"]["port"] = -1

    config_path = tmp_path / "invalid_config.yaml"
    config_path.write_text(yaml.dump(invalid_data, default_flow_style=False), encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        load_and_validate_config(config_path)

    assert exc_info.value.code == 1


# ─── Failure: Unwritable Log Directory ───────────────────────────────────────


def _make_dir_unwritable(path: Path) -> None:
    """Remove write permission from a directory, cross-platform.

    On POSIX: uses os.chmod with 0o444 (read-only for all).
    On Windows: uses icacls to deny Write access for the current user,
    because NTFS ignores POSIX permission bits on directories.
    """
    if sys.platform == "win32":
        import subprocess

        username = os.environ.get("USERNAME", os.environ.get("USER", ""))
        subprocess.run(
            ["icacls", str(path), "/deny", f"{username}:(W)"],
            check=True,
            capture_output=True,
        )
    else:
        os.chmod(path, 0o444)


def _restore_dir_writable(path: Path) -> None:
    """Restore write permission to a directory, cross-platform.

    On POSIX: restores rwxr-xr-x (0o755).
    On Windows: removes the explicit deny ACE added by _make_dir_unwritable.
    """
    if sys.platform == "win32":
        import subprocess

        username = os.environ.get("USERNAME", os.environ.get("USER", ""))
        subprocess.run(
            ["icacls", str(path), "/remove:d", username],
            check=True,
            capture_output=True,
        )
    else:
        os.chmod(path, 0o755)


def test_unwritable_log_dir_raises_configuration_error(
    tmp_path: Path,
    reset_root_logger,
):
    """configure_logging() must raise ConfigurationError for unwritable log dir.

    Uses icacls on Windows (deny Write ACE) and os.chmod on POSIX (0o444)
    to enforce a genuinely unwritable directory on both platforms.
    """
    unwritable_dir = tmp_path / "readonly_logs"
    unwritable_dir.mkdir()
    _make_dir_unwritable(unwritable_dir)

    try:
        with pytest.raises(ConfigurationError):
            configure_logging(unwritable_dir, "INFO", 50, 90)
    finally:
        _restore_dir_writable(unwritable_dir)


# ─── Audit DB Schema ──────────────────────────────────────────────────────────


def test_audit_db_schema_is_correct(
    log_dir: Path,
    tmp_path: Path,
    reset_root_logger,
):
    """signal_audit table must have the correct columns and WAL journal mode."""
    audit_path = tmp_path / "audit.sqlite"
    conn = configure_logging(log_dir, "INFO", 50, 90, audit_db_path=audit_path)
    assert conn is not None

    # Check columns via PRAGMA table_info
    cursor = conn.execute("PRAGMA table_info(signal_audit)")
    columns = {row[1] for row in cursor.fetchall()}
    expected_columns = {"id", "timestamp", "strategy_name", "domain_tag", "event_type", "payload"}
    assert expected_columns.issubset(columns)

    # Check WAL journal mode
    cursor = conn.execute("PRAGMA journal_mode")
    journal_mode = cursor.fetchone()[0]
    assert journal_mode == "wal"

    conn.close()


# ─── Log Output: JSON Structure ───────────────────────────────────────────────


def test_log_output_is_valid_json_with_required_fields(
    log_dir: Path,
    reset_root_logger,
):
    """Log output must be valid JSON with all required fields and correct values."""
    configure_logging(log_dir, "DEBUG", 50, 90)

    logging.getLogger("test.json").warning("test message", extra={"domain": "[SYSTEM.CORE]"})

    # Flush all handlers
    for handler in logging.getLogger().handlers:
        handler.flush()

    log_file = log_dir / "system.jsonl"
    assert log_file.exists()

    # Read last non-empty line
    lines = [line for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines, "Log file must contain at least one line"

    parsed = json.loads(lines[-1])

    # Assert required keys present
    required_keys = {"timestamp", "level", "domain", "module", "function", "line", "message"}
    assert required_keys.issubset(parsed.keys())

    # Assert specific values
    assert parsed["domain"] == "[SYSTEM.CORE]"
    assert parsed["level"] == "WARNING"
    assert parsed["message"] == "test message"


# ─── Full Startup Using SystemConfig Fields ───────────────────────────────────


def test_startup_uses_system_config_fields(
    tmp_path: Path,
    valid_config_file: Path,
    log_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_root_logger,
):
    """configure_logging() must work correctly with fields from SystemConfig."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFIG_PATH", raising=False)

    config = load_and_validate_config(valid_config_file)

    # Extract logging params from config
    conn = configure_logging(
        log_dir,
        config.logging.level,
        config.logging.rotate_max_mb,
        config.logging.retention_days,
    )

    # No exception raised, no audit DB requested → returns None
    assert conn is None
    assert (log_dir / "system.jsonl").exists()
