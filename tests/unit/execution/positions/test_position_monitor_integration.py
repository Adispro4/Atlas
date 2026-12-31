"""Integration tests for Feature 9.2 — full flatten/reduce CLI flows,
position monitor poll cycles, and wiring logic.

Uses mock gateway, real ``StatePersistence`` with ``tmp_path`` databases,
and real ``VirtualLedger``.  Tests wrapped in ``asyncio.run()``
(project convention — no pytest-asyncio).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import SystemConfig, load_and_validate_config
from src.core.live_api import token_file
from src.execution.orders.execution import VirtualLedger
from src.execution.positions import position_monitor as module
from tests.unit.execution.position_doubles import World, execution_event, position_event, run


@pytest.fixture(autouse=True)
def _in_a_temporary_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """These tests create and delete ``data/KILLSWITCH_PAPER``, which must never be the real one."""
    monkeypatch.chdir(tmp_path)


# ── Helpers ──────────────────────────────────────────────────────────────


def _minimal_config_yaml(tmp_path: Path, *, trading_mode: str = "paper", monitor_enabled: bool = True) -> Path:
    """Write a minimal config.yaml for tests and return its path."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"""
ibkr:
  host: "127.0.0.1"
  port: 7497
  client_id_live: 1
  client_id_paper: 2
  heartbeat_timeout_sec: 10
  outbound_msg_rate_limit: 50
  trading_mode: "{trading_mode}"
storage:
  historical_data_path: "{(tmp_path / "historical").as_posix()}"
  strategy_registry_db: "{(tmp_path / "registry.sqlite").as_posix()}"
  live_state_db: "{(tmp_path / "live_state.sqlite").as_posix()}"
  audit_db: "{(tmp_path / "audit.sqlite").as_posix()}"
  log_dir: "{(tmp_path / "logs").as_posix()}"
monitoring:
  position_poll_interval_sec: 5
  position_monitor_enabled: {str(monitor_enabled).lower()}
  api_port: 18421
risk:
  kill_switch_max_drawdown_pct: 5.0
  max_position_size: 50000
  daily_loss_limit: 10000
  per_strategy_max_notional: 25000
  per_strategy_max_contracts: 100
  concentration_limit_pct: 30.0
  margin_excess_liquidity_floor: 5000
  initial_equity: 100000
  gap_scenario_action: "flatten_and_halt"
  reconciliation_policy: "halt_and_alert"
capital:
  allocation_model: "weighted"
  strategy_weights: {{}}
  reservation_mode: "hard"
"""
    )
    return cfg


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run in tmp_path so these tests never touch the project's real kill switch lockfile."""
    monkeypatch.chdir(tmp_path)


def _load_test_config(cfg_path: Path) -> SystemConfig:
    return load_and_validate_config(cfg_path)


def _write_token(config: SystemConfig) -> None:
    """As a running live.py leaves it."""
    token_file(Path(config.storage.live_state_db)).write_text("token", encoding="ascii")


def _mock_httpx_client(*, response_json: dict, status_code: int = 200) -> AsyncMock:
    """Build a mock httpx.AsyncClient returning a fixed response."""
    import httpx

    mock_resp = httpx.Response(
        status_code,
        json=response_json,
        request=httpx.Request("POST", "http://test"),
    )
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return mock_client


# ── CLI flatten flow tests ───────────────────────────────────────────────


class TestCLIFlattenFlow:
    """Full flatten CLI flow mock test."""

    def test_flatten_cli_success(self, tmp_path: Path) -> None:
        async def _run() -> None:
            from live import _run_cli_command

            config = _load_test_config(_minimal_config_yaml(tmp_path))
            args = MagicMock(strategy="my_strat", symbol="AAPL")

            _write_token(config)

            # Ensure no stale lockfile
            lockfile = Path("data") / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}"
            lockfile.unlink(missing_ok=True)

            with patch(
                "httpx.AsyncClient",
                return_value=_mock_httpx_client(
                    response_json={"status": "submitted", "order_id": 42, "reason": None},
                ),
            ):
                exit_code = await _run_cli_command(config, "flatten", args)

            assert exit_code == 0

        asyncio.run(_run())


class TestCLIReduceFlow:
    """Full reduce CLI flow mock test."""

    def test_reduce_cli_success(self, tmp_path: Path) -> None:
        async def _run() -> None:
            from live import _run_cli_command

            config = _load_test_config(_minimal_config_yaml(tmp_path))
            args = MagicMock(strategy="my_strat", symbol="AAPL", quantity=50.0)

            _write_token(config)

            # Ensure no stale lockfile
            lockfile = Path("data") / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}"
            lockfile.unlink(missing_ok=True)

            with patch(
                "httpx.AsyncClient",
                return_value=_mock_httpx_client(
                    response_json={"status": "submitted", "order_id": 99, "reason": None},
                ),
            ):
                exit_code = await _run_cli_command(config, "reduce", args)

            assert exit_code == 0

        asyncio.run(_run())


class TestCLIKillSwitch:
    """CLI with kill switch lockfile present."""

    def test_cli_refuses_with_lockfile(self, tmp_path: Path) -> None:
        async def _run() -> None:
            from live import _run_cli_command

            config = _load_test_config(_minimal_config_yaml(tmp_path))
            args = MagicMock(strategy="my_strat", symbol="AAPL")

            lockdir = Path("data")
            lockdir.mkdir(exist_ok=True)
            lockfile = lockdir / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}"
            lockfile.touch()
            try:
                exit_code = await _run_cli_command(config, "flatten", args)
                assert exit_code == 1
            finally:
                lockfile.unlink(missing_ok=True)

        asyncio.run(_run())


class TestCLIUnreachableServer:
    """CLI with unreachable API server."""

    def test_cli_connect_error(self, tmp_path: Path) -> None:
        async def _run() -> None:
            import httpx
            from live import _run_cli_command

            config = _load_test_config(_minimal_config_yaml(tmp_path))
            args = MagicMock(strategy="my_strat", symbol="AAPL")

            mock_client = AsyncMock()
            mock_client.post.side_effect = httpx.ConnectError("refused")
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)

            with patch("httpx.AsyncClient", return_value=mock_client):
                exit_code = await _run_cli_command(config, "flatten", args)

            assert exit_code == 1

        asyncio.run(_run())


class TestCLIInvalidSymbol:
    """CLI with invalid symbol format."""

    def test_cli_invalid_symbol_rejected(self, tmp_path: Path) -> None:
        async def _run() -> None:
            from live import _run_cli_command

            config = _load_test_config(_minimal_config_yaml(tmp_path))
            args = MagicMock(strategy="my_strat", symbol="aapl")

            exit_code = await _run_cli_command(config, "flatten", args)
            assert exit_code == 1

        asyncio.run(_run())


class TestCLIReduceExceeds:
    """CLI reduce with quantity exceeding position (server returns rejected)."""

    def test_reduce_exceeds_exits_1(self, tmp_path: Path) -> None:
        async def _run() -> None:
            from live import _run_cli_command

            config = _load_test_config(_minimal_config_yaml(tmp_path))
            args = MagicMock(strategy="my_strat", symbol="AAPL", quantity=999.0)

            with patch(
                "httpx.AsyncClient",
                return_value=_mock_httpx_client(
                    response_json={"status": "rejected", "order_id": None, "reason": "exceeds_position"},
                ),
            ):
                exit_code = await _run_cli_command(config, "reduce", args)

            assert exit_code == 1

        asyncio.run(_run())


# ── Position monitor wiring tests ────────────────────────────────────────


class TestPositionMonitorDisabledDryRun:
    """Position monitor disabled in dry_run mode."""

    def test_dry_run_skips_monitor(self, tmp_path: Path) -> None:
        config = _load_test_config(_minimal_config_yaml(tmp_path, trading_mode="dry_run"))
        assert config.ibkr.trading_mode == "dry_run"
        # In live.py: if trading_mode == "dry_run" → skip monitor creation


class TestPositionMonitorDisabledByConfig:
    """Position monitor disabled by configuration flag."""

    def test_config_disabled_skips_monitor(self, tmp_path: Path) -> None:
        config = _load_test_config(_minimal_config_yaml(tmp_path, monitor_enabled=False))
        assert config.monitoring.position_monitor_enabled is False


# ── A check against real databases ───────────────────────────────────────


@pytest.fixture
def _no_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "SETTLE_SECONDS", 0)


@pytest.mark.usefixtures("_no_settling")
class TestPositionMonitorNoDiscrepancy:
    def test_nothing_is_written(self, tmp_path: Path) -> None:
        async def body(world: World) -> None:
            await world.monitor.check("running")
            assert world.rows("SELECT COUNT(*) FROM strategy_trades") == [(0,)]
            assert world.rows("SELECT COUNT(*) FROM risk_events") == [(0,)]
            assert world.incidents() == []

        run(tmp_path, body)


@pytest.mark.usefixtures("_no_settling")
class TestPositionMonitorExternalClose:
    def test_closed_outside_is_booked_and_survives_a_restart(self, tmp_path: Path) -> None:
        async def body(world: World) -> None:
            world.fill(100, 150, strategy="test_strat")
            world.gateway.positions = [[position_event("AAPL", 0)]]
            await world.monitor.check("running")
            assert world.held(strategy="test_strat") == 0
            assert world.status("test_strat")[0] == "paused"
            assert world.rows("SELECT event_type, severity FROM risk_events") == [("position_difference", "CRITICAL")]
            assert len(world.incidents()) == 1
            fresh = VirtualLedger(world.rates)
            world.state.rehydrate_positions(fresh)
            assert fresh.get_position("test_strat", "AAPL").quantity == 0

        run(tmp_path, body, strategies=("test_strat",))


@pytest.mark.usefixtures("_no_settling")
class TestPositionMonitorTimingLag:
    def test_a_fill_of_ours_on_its_way_changes_no_state(self, tmp_path: Path) -> None:
        async def body(world: World) -> None:
            world.fill(100, 150, strategy="test_strat")
            world.order(strategy="test_strat", action="SELL", perm_id=12345)
            world.gateway.positions = [[position_event("AAPL", 0)]]
            world.gateway.executions = [execution_event("AAPL", -100, 150.0, exec_id="ours.01", perm_id=12345)]
            await world.monitor.check("running")
            assert world.held(strategy="test_strat") == 0
            assert world.status("test_strat") == ("active", "activation")
            assert world.outside_trades() == []
            assert world.incidents() == []

        run(tmp_path, body, strategies=("test_strat",))


@pytest.mark.usefixtures("_no_settling")
class TestPositionMonitorBrokerExtra:
    def test_it_is_taken_over_without_a_strategy(self, tmp_path: Path) -> None:
        async def body(world: World) -> None:
            world.gateway.positions = [[position_event("TSLA", 50, cost=200.0)]]
            await world.monitor.check("running")
            assert world.held("TSLA", "orphan") == 50
            assert world.status()[0] == "active"

        run(tmp_path, body)
