"""Shared pytest fixtures and hooks for the test suite.

Hooks added in Task 8.2
-----------------------
* ``pytest_addoption`` — registers the ``--run-live`` CLI flag.
* ``pytest_collection_modifyitems`` — auto-skips any test decorated with
  ``@pytest.mark.live_connection`` unless the operator explicitly opts in
  via ``--run-live`` or the ``IBKR_LIVE_TESTS=1`` environment variable.

Live tests run by default: ``pytest_configure`` sets both opt-in variables
unless they are already set (``IBKR_LIVE_TESTS=0`` turns ``live_connection``
tests off again). Before any live test runs, ``pytest_collection_finish``
checks that TWS is logged into a paper account and aborts the run if not.

Requirement Trace: Req 14.3, 14.4, 14.5
"""

import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from hypothesis import HealthCheck, settings

from tests import write_guard


# ---------------------------------------------------------------------------
# Hypothesis default profile — disable deadline for I/O-heavy property tests.
# Many property tests create temp SQLite DBs and Parquet files per example;
# the default 200ms deadline causes flaky failures under full-suite contention.
# Individual tests may still set @settings(deadline=...) to override.
# ---------------------------------------------------------------------------
settings.register_profile("ci", deadline=None, suppress_health_check=[HealthCheck.too_slow])
settings.load_profile("ci")


# No test may send a message to the operator. An empty value is not replaced by the one in .env.
os.environ["TELEGRAM_BOT_TOKEN"] = ""


# ---------------------------------------------------------------------------
# Live-connection gate constants
# ---------------------------------------------------------------------------

_LIVE_MARKER: str = "live_connection"
_ENV_VAR: str = "IBKR_LIVE_TESTS"
_CLI_FLAG: str = "--run-live"

_SKIP_REASON: str = "live_connection test skipped — pass --run-live or set IBKR_LIVE_TESTS=1 to enable"

_TWS_MARKER: str = "requires_tws"
_TWS_ENV_VAR: str = "TWS_HOST"
_TWS_CLI_FLAG: str = "--run-tws"

_TWS_SKIP_REASON: str = "requires_tws test skipped — pass --run-tws or set TWS_HOST env var to enable"


# ---------------------------------------------------------------------------
# Paper-account guard
# ---------------------------------------------------------------------------

_PAPER_PREFIXES: tuple[str, ...] = ("DU", "DF")
_GUARD_CLIENT_ID: int = 997
_CONFIG_PATH: Path = Path(__file__).resolve().parent.parent / "config" / "config.yaml"


def _managed_accounts(host: str, port: int, timeout: float = 10.0) -> list[str]:
    """Return the account IDs TWS reports on this port, or [] if it does not answer."""
    from ibapi.client import EClient
    from ibapi.wrapper import EWrapper

    accounts: list[str] = []
    received = threading.Event()

    class _Probe(EWrapper, EClient):
        def __init__(self) -> None:
            EClient.__init__(self, self)

        def managedAccounts(self, accountsList: str) -> None:  # noqa: N802, N803
            accounts.extend(a.strip() for a in accountsList.split(",") if a.strip())
            received.set()

    probe = _Probe()
    probe.connect(host, port, _GUARD_CLIENT_ID)
    if probe.isConnected():
        threading.Thread(target=probe.run, daemon=True).start()
        received.wait(timeout)
        probe.disconnect()
    return accounts


def pytest_collection_finish(session: "pytest.Session") -> None:
    """Abort before any live test unless every TWS account is a paper account."""
    if session.config.getoption("collectonly", default=False):
        return
    will_run_live = any(
        (item.get_closest_marker(_LIVE_MARKER) or item.get_closest_marker(_TWS_MARKER))
        and not item.get_closest_marker("skip")
        for item in session.items
    )
    if not will_run_live:
        return

    ibkr = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))["ibkr"]
    # Some live tests hardcode 7497, the rest use the configured port.
    for port in sorted({7497, int(ibkr["port"])}):
        accounts = _managed_accounts(ibkr["host"], port)
        if not accounts:
            pytest.exit(f"Live tests not run: no account reported by TWS on port {port}.", returncode=2)
        if not all(a.startswith(_PAPER_PREFIXES) for a in accounts):
            pytest.exit(f"Live tests not run: TWS on port {port} is not a paper account.", returncode=2)


# ---------------------------------------------------------------------------
# pytest hooks
# ---------------------------------------------------------------------------


def pytest_addoption(parser: "pytest.Parser") -> None:
    """Register the --run-live and --run-tws CLI options.

    When supplied, the corresponding marker's tests are included in the run.
    Without them (or their env var equivalents), they are automatically skipped.
    """
    parser.addoption(
        _CLI_FLAG,
        action="store_true",
        default=False,
        help=(
            "Run tests marked with @pytest.mark.live_connection. "
            "Requires an active TWS/IB Gateway paper connection. "
            "Alternatively, set the IBKR_LIVE_TESTS=1 environment variable."
        ),
    )
    parser.addoption(
        _TWS_CLI_FLAG,
        action="store_true",
        default=False,
        help=(
            "Run tests marked with @pytest.mark.requires_tws. "
            "Requires a live TWS/IB Gateway connection on the configured port. "
            "Alternatively, set the TWS_HOST environment variable."
        ),
    )


def pytest_collection_modifyitems(config: "pytest.Config", items: list["pytest.Item"]) -> None:
    """Auto-skip live_connection and requires_tws tests unless the operator opts in.

    live_connection opt-in paths (either is sufficient):
      1. Pass ``--run-live`` on the pytest command line.
      2. Set ``IBKR_LIVE_TESTS=1`` in the process environment.

    requires_tws opt-in paths (either is sufficient):
      1. Pass ``--run-tws`` on the pytest command line.
      2. Set ``TWS_HOST`` in the process environment (any non-empty value).

    Any test carrying the respective marker that does NOT meet either condition
    receives a ``pytest.mark.skip`` decoration at collection time.
    """
    run_live: bool = config.getoption(_CLI_FLAG, default=False)
    env_live: bool = os.environ.get(_ENV_VAR, "").strip() == "1"

    run_tws: bool = config.getoption(_TWS_CLI_FLAG, default=False)
    env_tws: bool = bool(os.environ.get(_TWS_ENV_VAR, "").strip())

    skip_live = pytest.mark.skip(reason=_SKIP_REASON)
    skip_tws = pytest.mark.skip(reason=_TWS_SKIP_REASON)

    for item in items:
        if not (run_live or env_live) and item.get_closest_marker(_LIVE_MARKER) is not None:
            item.add_marker(skip_live, append=False)
        if not (run_tws or env_tws) and item.get_closest_marker(_TWS_MARKER) is not None:
            item.add_marker(skip_tws, append=False)


@pytest.fixture(autouse=True)
def _no_writes_into_project_folders(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail a test that writes into the real research/, logs/ or data/ folder.

    Notes are emptied after each test, not before it, so that writes made while
    module fixtures were set up count against the first test that uses them.
    """
    yield
    paths = write_guard.take_notes()
    if request.node.get_closest_marker(_LIVE_MARKER) or request.node.get_closest_marker(_TWS_MARKER):
        return
    if paths:
        listed = "\n".join(f"  {path}" for path in paths)
        pytest.fail(f"Test wrote into the real project folders, use tmp_path instead:\n{listed}", pytrace=False)


@pytest.fixture
def tmp_config_dir(tmp_path: Path) -> Path:
    """Create a temporary directory with a valid config.yaml file.

    Returns the Path to the directory. Cleaned up after test.
    """
    config_data = {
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
            "max_position_size": 50000,
            "daily_loss_limit": 10000,
            "per_strategy_max_notional": 25000,
            "per_strategy_max_contracts": 100,
            "concentration_limit_pct": 30.0,
            "margin_excess_liquidity_floor": 5000,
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
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump(config_data, default_flow_style=False), encoding="utf-8")
    return tmp_path


@pytest.fixture
def valid_config_yaml(tmp_path: Path) -> Path:
    """Return a Path to a valid minimal config.yaml in a temp directory.

    The YAML contains all required sections with safe defaults matching
    the SystemConfig schema.
    """
    config_data = {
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
            "max_position_size": 50000,
            "daily_loss_limit": 10000,
            "per_strategy_max_notional": 25000,
            "per_strategy_max_contracts": 100,
            "concentration_limit_pct": 30.0,
            "margin_excess_liquidity_floor": 5000,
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
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump(config_data, default_flow_style=False), encoding="utf-8")
    return config_path


@pytest.fixture
def tmp_log_dir(tmp_path: Path) -> Path:
    """Create a temporary directory suitable for log file output.

    Returns the Path. Cleaned up after test.
    """
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    return log_dir


def pytest_configure(config):
    """Enable live tests by default, watch for writes and patch Zipline's cleanup on Windows.

    Zipline sets ``tempfile.tempdir`` to a custom tmpdir and registers an
    ``atexit`` handler that ``shutil.rmtree``'s it.  On Windows, SQLite files
    inside that tmpdir may still be locked briefly after close, causing
    ``PermissionError`` at process exit and a misleading exit code 1.

    This hook patches ``shutil.rmtree`` globally so any call targeting
    Zipline's tempdir uses ``ignore_errors=True``.  All other rmtree calls
    are unaffected.
    """
    import sys

    write_guard.install()
    os.environ.setdefault(_ENV_VAR, "1")
    os.environ.setdefault(_TWS_ENV_VAR, "127.0.0.1")

    if sys.platform != "win32":
        return

    try:
        import shutil
        import tempfile
        import warnings as _warnings

        with _warnings.catch_warnings():
            _warnings.filterwarnings("ignore", category=DeprecationWarning)
            import zipline  # noqa: F401

        zipline_tempdir = tempfile.tempdir
        if zipline_tempdir is None:
            return

        _original_rmtree = shutil.rmtree

        def _patched_rmtree(path, *args, **kwargs):
            if str(path).startswith(str(zipline_tempdir)):
                return _original_rmtree(path, ignore_errors=True)
            return _original_rmtree(path, *args, **kwargs)

        shutil.rmtree = _patched_rmtree

    except ImportError:
        pass
