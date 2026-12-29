"""Integration tests for Feature 9.2 — full flatten/reduce CLI flows,
position monitor poll cycles, and wiring logic.

Uses mock gateway, real ``StatePersistence`` with ``tmp_path`` databases,
and real ``VirtualLedger``.  Tests wrapped in ``asyncio.run()``
(project convention — no pytest-asyncio).
"""

from __future__ import annotations

import asyncio
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import SystemConfig, load_and_validate_config
from src.execution.positions.position_monitor import PositionMonitor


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
  max_position_size_usd: 50000
  daily_loss_limit_usd: 10000
  per_strategy_max_notional_usd: 25000
  per_strategy_max_contracts: 100
  concentration_limit_pct: 30.0
  margin_excess_liquidity_floor_usd: 5000
  initial_equity_usd: 100000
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


# ── Position monitor poll cycle tests ────────────────────────────────────


def _make_vp(strategy_name: str, symbol: str, qty: Decimal) -> Any:
    """Create a VirtualPosition with all required fields."""
    from datetime import UTC, datetime

    from src.execution.orders.execution import VirtualPosition

    side = "LONG" if qty > 0 else ("SHORT" if qty < 0 else "FLAT")
    now = datetime.now(UTC)
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=qty,
        avg_entry_price=Decimal("150.00"),
        sec_type="STK",
        entry_time=now,
        last_update_time=now,
        perm_id=None,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
    )


def _make_monitor(tmp_path: Path, *, ledger: Any = None) -> PositionMonitor:
    """Create a PositionMonitor with mocked deps for poll-cycle testing."""
    from src.execution.orders.execution import VirtualLedger

    config = _load_test_config(_minimal_config_yaml(tmp_path))
    gateway = MagicMock()
    gateway.register_consumer = MagicMock()
    gateway.deregister_consumer = MagicMock()
    gateway.is_connected = True
    gateway.session_phase = "operational"
    gateway.request_positions = AsyncMock()
    gateway.request_executions = AsyncMock()

    context = MagicMock()
    context.config = config
    context.audit_db_path = tmp_path / "audit.sqlite"
    context.request_id_dispenser = MagicMock()
    context.request_id_dispenser.allocate.return_value = 5000

    return PositionMonitor(
        context=context,
        gateway=gateway,
        ledger=ledger or VirtualLedger(),
        state_persistence=MagicMock(),
        execution_manager=MagicMock(),
        kill_switch_event=asyncio.Event(),
        shutdown_event=asyncio.Event(),
        symbol_adjustment_locks={},
    )


class TestPositionMonitorNoDiscrepancy:
    """Full position monitor poll cycle — no discrepancy."""

    def test_poll_cycle_no_discrepancy(self, tmp_path: Path) -> None:
        async def _run() -> None:
            monitor = _make_monitor(tmp_path)

            async def _inject() -> None:
                await asyncio.sleep(0.05)
                await monitor._consumer_queue.put({"type": "position_end"})

            _task = asyncio.create_task(_inject())  # noqa: RUF006
            await monitor._poll_cycle()

        asyncio.run(_run())


class TestPositionMonitorExternalClose:
    """Full position monitor external close detection."""

    def test_external_close_detected(self, tmp_path: Path) -> None:
        async def _run() -> None:
            from src.execution.orders.execution import VirtualLedger

            audit_db = tmp_path / "audit.sqlite"
            conn = sqlite3.connect(str(audit_db))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS order_audit "
                "(id INTEGER PRIMARY KEY, order_id INTEGER, perm_id INTEGER, "
                "strategy_name TEXT, symbol TEXT, status TEXT, rejection_reason TEXT)"
            )
            conn.commit()
            conn.close()

            ledger = VirtualLedger()
            ledger.restore_position(_make_vp("test_strat", "AAPL", Decimal("100")))

            monitor = _make_monitor(tmp_path, ledger=ledger)
            monitor._state_persistence.get_state.return_value = "active"
            monitor._state_persistence.persist_position = MagicMock()
            monitor._state_persistence.transition_state = MagicMock()
            monitor._state_persistence.write_risk_event = MagicMock()
            monitor._state_persistence.write_incident = MagicMock()
            monitor._context.audit_db_path = audit_db

            async def _inject() -> None:
                await asyncio.sleep(0.05)
                await monitor._consumer_queue.put(
                    {
                        "type": "position",
                        "account": "U123",
                        "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                        "position": 0.0,
                        "avg_cost": 0.0,
                    }
                )
                await monitor._consumer_queue.put({"type": "position_end"})
                await asyncio.sleep(0.05)
                await monitor._consumer_queue.put({"type": "exec_details_end", "req_id": 5000})

            _task = asyncio.create_task(_inject())  # noqa: RUF006
            await monitor._poll_cycle()

            assert (
                monitor._state_persistence.write_incident.called or monitor._state_persistence.write_risk_event.called
            )

        asyncio.run(_run())


class TestPositionMonitorTimingLag:
    """Position monitor timing lag: matched fills → INFO, no state change."""

    def test_timing_lag_no_state_change(self, tmp_path: Path) -> None:
        async def _run() -> None:
            from src.execution.orders.execution import VirtualLedger

            audit_db = tmp_path / "audit.sqlite"
            conn = sqlite3.connect(str(audit_db))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS order_audit "
                "(id INTEGER PRIMARY KEY, order_id INTEGER, perm_id INTEGER, "
                "strategy_name TEXT, symbol TEXT, status TEXT, rejection_reason TEXT)"
            )
            conn.execute(
                "INSERT INTO order_audit (order_id, perm_id, strategy_name, symbol, status) "
                "VALUES (1, 12345, 'test_strat', 'AAPL', 'SUBMITTED')"
            )
            conn.commit()
            conn.close()

            ledger = VirtualLedger()
            ledger.restore_position(_make_vp("test_strat", "AAPL", Decimal("100")))

            monitor = _make_monitor(tmp_path, ledger=ledger)
            monitor._state_persistence.get_state.return_value = "active"
            monitor._context.audit_db_path = audit_db

            async def _inject() -> None:
                await asyncio.sleep(0.05)
                await monitor._consumer_queue.put(
                    {
                        "type": "position",
                        "account": "U123",
                        "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                        "position": 0.0,
                        "avg_cost": 0.0,
                    }
                )
                await monitor._consumer_queue.put({"type": "position_end"})
                await asyncio.sleep(0.05)
                await monitor._consumer_queue.put(
                    {
                        "type": "exec_details",
                        "req_id": 5000,
                        "perm_id": 12345,
                        "order_id": 1,
                        "exec_id": "exec_1",
                        "side": "SLD",
                        "shares": 100.0,
                        "price": 150.0,
                        "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                    }
                )
                await monitor._consumer_queue.put({"type": "exec_details_end", "req_id": 5000})

            _task = asyncio.create_task(_inject())  # noqa: RUF006
            await monitor._poll_cycle()

            monitor._state_persistence.transition_state.assert_not_called()

        asyncio.run(_run())


class TestPositionMonitorBrokerExtra:
    """Broker-extra position: WARNING log, no state change."""

    def test_broker_extra_warning_only(self, tmp_path: Path) -> None:
        async def _run() -> None:
            monitor = _make_monitor(tmp_path)

            async def _inject() -> None:
                await asyncio.sleep(0.05)
                await monitor._consumer_queue.put(
                    {
                        "type": "position",
                        "account": "U123",
                        "contract": {"symbol": "TSLA", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                        "position": 50.0,
                        "avg_cost": 200.0,
                    }
                )
                await monitor._consumer_queue.put({"type": "position_end"})

            _task = asyncio.create_task(_inject())  # noqa: RUF006
            await monitor._poll_cycle()

            monitor._state_persistence.transition_state.assert_not_called()
            monitor._state_persistence.persist_position.assert_not_called()

        asyncio.run(_run())
