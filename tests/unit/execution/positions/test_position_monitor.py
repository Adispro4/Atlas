"""``PositionMonitor``: the comparison of positions with IBKR while Atlas runs (R91).

The ledger and both databases are real; the broker is a fake that answers requests with events.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.core.errors import IBKRError
from src.execution.positions import position_monitor as module
from tests.unit.execution.position_doubles import execution_event, position_event, run


if TYPE_CHECKING:
    from tests.unit.execution.position_doubles import World


@pytest.fixture(autouse=True)
def _no_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "SETTLE_SECONDS", 0)


def _long_100(world: World) -> None:
    world.fill(100, 100)


def _nothing_changed(world: World) -> None:
    assert world.held() == 100
    assert world.stored_position() == 100
    assert world.outside_trades() == []
    assert world.status() == ("active", "activation")
    assert world.steps == []
    assert world.alerts() == []


async def _ticks(world: World, until: Any, *, limit: float = 5.0) -> None:
    """Run the timer until *until* holds, then shut it down."""
    world.monitor._interval = 0.001  # type: ignore[assignment]
    task = asyncio.create_task(world.monitor.run())
    async with asyncio.timeout(limit):
        while not until():
            await asyncio.sleep(0.001)
    world.shutdown.set()
    await task


# ── One check ────────────────────────────────────────────────────────────


def test_agreement_is_recorded_and_nothing_else_happens(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 100)]]
        await world.monitor.check("running")
        last = world.changes.last_check
        assert last is not None
        assert (last.occasion, last.result, last.differences) == ("running", "agreed", [])
        assert world.changes.last_with_differences is None
        assert world.gateway.calls == ["register", "positions", "deregister"]
        _nothing_changed(world)

    run(tmp_path, body)


def test_a_fill_of_ours_that_is_only_in_the_executions_is_applied(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.order(perm_id=7, quantity=100)
        world.gateway.positions = [[position_event("AAPL", 100)]]
        world.gateway.executions = [
            execution_event("AAPL", 100, 101.0, exec_id="ours.01", perm_id=7),
            {"type": "commission_report", "exec_id": "ours.01", "commission": 1.5, "currency": "USD"},
        ]
        await world.monitor.check("running")
        assert world.held() == 100
        assert world.stored_position() == 100
        assert world.rows("SELECT commission FROM strategy_trades") == [(1.5,)]
        assert world.outside_trades() == []
        assert world.status() == ("active", "activation")
        assert world.steps == []
        assert world.alerts() == []
        assert world.changes.last_check is not None
        assert world.changes.last_check.result == "agreed"

    run(tmp_path, body)


def test_a_difference_that_vanishes_changes_nothing(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60)], [position_event("AAPL", 100)]]
        await world.monitor.check("running")
        assert world.changes.last_check is not None
        assert world.changes.last_check.result == "agreed"
        assert world.locks == {}
        _nothing_changed(world)

    run(tmp_path, body)


def test_a_difference_that_keeps_changing_waits_for_the_next_check(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", quantity)] for quantity in (90, 80, 70, 60)]
        await world.monitor.check("running")
        assert world.gateway.calls.count("positions") == 4, "once, and then three comparisons"
        assert world.changes.last_check is None
        assert world.locks == {}
        _nothing_changed(world)

        await world.monitor.check("running")  # it stays at 60 now
        assert world.held() == 60
        assert world.status()[0] == "paused"

    run(tmp_path, body)


def test_a_difference_that_changes_once_and_then_stays_is_taken_over(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 80)], [position_event("AAPL", 60)]]
        await world.monitor.check("running")
        assert world.held() == 60
        assert world.outside_trades() == [("s", "AAPL", "SELL", 40, 100, 1)]

    run(tmp_path, body)


def test_a_difference_that_persists_is_taken_over_and_pauses(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60)]]
        world.gateway.executions = [execution_event("AAPL", -40, 105.0)]
        await world.monitor.check("running")
        assert world.held() == 60
        assert world.stored_position() == 60
        assert world.outside_trades() == [("s", "AAPL", "SELL", 40, 105, 0)]
        assert world.status() == ("paused", "its position differed from IBKR: Atlas had 100 AAPL, IBKR has 60")
        assert world.locks == {}
        (alert,) = world.alerts()
        assert "Atlas had 100, IBKR has 60" in alert
        assert len(world.incidents()) == 1
        last = world.changes.last_check
        assert last is not None
        assert (last.occasion, last.result) == ("running", "taken over")

    run(tmp_path, body)


def test_a_position_without_a_strategy_is_taken_over_while_running(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.gateway.positions = [[position_event("MSFT", 30, cost=50.0)]]
        await world.monitor.check("running")
        assert world.held("MSFT", "orphan") == 30
        assert world.outside_trades() == [("orphan", "MSFT", "BUY", 30, 50, 0)]
        assert world.status() == ("active", "activation")
        assert world.steps == ["learn MSFT", "restore"]

    run(tmp_path, body)


def test_symbols_are_locked_while_it_is_unclear_what_is_held(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60)]]
        seen: list[dict[str, bool]] = []
        locks: list[asyncio.Event] = []

        def look() -> None:
            seen.append({symbol: lock.is_set() for symbol, lock in world.locks.items()})
            locks.extend(world.locks.values())

        world.gateway.on_executions = look
        await world.monitor.check("running")
        assert seen == [{"AAPL": False}]
        assert locks[0].is_set(), "who waited for it goes on"
        assert world.locks == {}

    run(tmp_path, body)


@pytest.mark.parametrize("which", ["kill", "shutdown"])
def test_nothing_changes_if_atlas_is_stopping(tmp_path: Path, which: str) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60)]]
        event = world.kill if which == "kill" else world.shutdown
        world.gateway.on_executions = event.set
        await world.monitor.check("running")
        assert world.changes.last_check is None
        assert world.locks == {}
        _nothing_changed(world)

    run(tmp_path, body)


@pytest.mark.parametrize("request_that_fails", ["positions", "executions"])
def test_no_answer_from_ibkr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_that_fails: str) -> None:
    monkeypatch.setattr(module, "_ANSWER_TIMEOUT_SECONDS", 0.01)

    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60)]]
        world.gateway.silent = {request_that_fails}
        with pytest.raises(TimeoutError):
            await world.monitor.check("running")
        assert world.gateway.consumers == {}
        assert world.locks == {}
        _nothing_changed(world)

    run(tmp_path, body)


@pytest.mark.parametrize("error", [IBKRError(1100, "transient", "lost"), RuntimeError("boom")])
def test_the_consumer_is_deregistered_after_any_error(tmp_path: Path, error: Exception) -> None:
    async def body(world: World) -> None:
        world.gateway.error = error
        with pytest.raises(type(error)):
            await world.monitor.check("running")
        assert world.gateway.calls == ["register", "positions", "deregister"]

    run(tmp_path, body)


def test_invalid_and_stray_events_are_left_out(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        invalid = position_event("BAD", 5)
        del invalid["avg_cost"]
        stray = execution_event("AAPL", -40, 105.0)
        world.gateway.positions = [[invalid, stray, position_event("AAPL", 100)]]
        await world.monitor.check("running")
        _nothing_changed(world)

    run(tmp_path, body)


def test_a_repeated_report_of_a_position_counts_once(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60), position_event("AAPL", 100)]]
        await world.monitor.check("running")
        _nothing_changed(world)

    run(tmp_path, body)


def test_two_checks_do_not_overlap(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 100)]]

        async def slow() -> None:
            await asyncio.sleep(0.01)

        world.gateway.on_positions = slow
        await asyncio.gather(world.monitor.check("running"), world.monitor.check("reconnection"))
        assert world.gateway.calls == ["register", "positions", "deregister"] * 2

    run(tmp_path, body)


def test_after_a_take_over_symbols_entries_and_stops_follow_in_order(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60), position_event("MSFT", 30)]]
        await world.monitor.check("running")
        assert sorted(world.steps[:2]) == ["learn AAPL", "learn MSFT"]
        assert world.steps[2:] == ["withdraw s", "restore"]

    run(tmp_path, body)


# ── Differences that stay ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("policy", "currency", "problem"),
    [
        ("auto_adopt", "GBP", "another currency"),
        ("halt_and_alert", "USD", "risk.reconciliation_policy"),
    ],
)
def test_atlas_keeps_its_figure_and_reports_it_once(tmp_path: Path, policy: str, currency: str, problem: str) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        here = [position_event("AAPL", 100)]
        there = (
            [position_event("AAPL", 60)] if currency == "USD" else [*here, position_event("AAPL", 7, currency="GBP")]
        )
        world.gateway.positions = [there]

        await world.monitor.check("running")
        assert world.held() == 100
        assert world.outside_trades() == []
        assert world.status()[0] == "paused"
        last = world.changes.last_check
        assert last is not None
        assert (last.result, last.problem is not None and problem in last.problem) == ("not settled", True)
        assert last.differences[0].paused == ["s"]
        assert "withdraw s" in world.steps
        assert len(world.alerts()) == 1
        assert len(world.incidents()) == 1

        await world.monitor.check("running")
        assert len(world.alerts()) == 1, "reported once"
        assert len(world.incidents()) == 1
        assert world.changes.last_check is not None
        assert world.changes.last_check.result == "not settled"

        changed = (
            [position_event("AAPL", 50)] if currency == "USD" else [*here, position_event("AAPL", 9, currency="GBP")]
        )
        world.gateway.positions = [changed]
        await world.monitor.check("running")
        assert len(world.alerts()) == 2, "the figure changed"

        world.gateway.positions = [here]
        await world.monitor.check("running")
        assert world.changes.last_check is not None
        assert world.changes.last_check.result == "agreed"
        world.gateway.positions = [changed]
        await world.monitor.check("running")
        assert len(world.alerts()) == 3, "reported again after it was gone"

    run(tmp_path, body, policy=policy)


def test_a_foreign_listing_does_not_hold_back_the_other_differences(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60), position_event("AAPL", 7, currency="GBP")]]
        await world.monitor.check("running")
        assert world.held() == 60
        assert world.outside_trades() == [("s", "AAPL", "SELL", 40, 100, 1)]
        assert len(world.alerts()) == 2

    run(tmp_path, body)


def test_a_database_that_cannot_be_written_leaves_everything_as_it_was(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60)]]
        world.gateway.executions = [execution_event("AAPL", -40, 105.0)]
        entry = world.ledger.entry("s", "AAPL")
        world.state.get_connection().execute(
            "CREATE TRIGGER full BEFORE INSERT ON outside_executions BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        with pytest.raises(sqlite3.Error, match="disk full"):
            await world.monitor.check("running")
        assert world.ledger.entry("s", "AAPL") == entry
        assert world.gateway.consumers == {}
        assert world.locks == {}
        _nothing_changed(world)
        assert not world.state.is_outside_execution_known("out1.01")

        world.state.get_connection().execute("DROP TRIGGER full")
        await world.monitor.check("running")
        assert world.outside_trades() == [("s", "AAPL", "SELL", 40, 105, 0)]

    run(tmp_path, body)


# ── The timer ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("why", ["kill switch", "disconnected", "not operational", "no session"])
def test_the_timer_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    async def body(world: World) -> None:
        looked: list[bool] = []
        must_wait = world.monitor._must_wait

        def count() -> bool:
            looked.append(True)
            return must_wait()

        monkeypatch.setattr(world.monitor, "_must_wait", count)
        if why == "kill switch":
            world.kill.set()
        elif why == "disconnected":
            world.gateway.is_connected = False
        elif why == "not operational":
            world.state.update_phase("shutting_down")
        else:
            monkeypatch.setattr(world.state, "get_session_state", lambda: None)
        await _ticks(world, lambda: len(looked) >= 3)
        assert world.gateway.calls == []

    run(tmp_path, body)


def test_the_timer_does_nothing_after_shutdown(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.shutdown.set()
        await world.monitor.run()
        assert world.gateway.calls == []

    run(tmp_path, body)


def test_the_timer_checks(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.gateway.positions = [[position_event("AAPL", 60)]]
        await _ticks(world, lambda: "restore" in world.steps)
        assert world.held() == 60
        assert world.gateway.consumers == {}

    run(tmp_path, body)


@pytest.mark.parametrize(
    "error",
    [IBKRError(1100, "transient", "lost"), TimeoutError(), sqlite3.OperationalError("locked"), RuntimeError("boom")],
)
def test_three_failures_in_a_row_raise_one_alarm_and_it_goes_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    async def body(world: World) -> None:
        world.gateway.error = error
        await _ticks(world, lambda: world.gateway.calls.count("positions") >= 6)
        (alert,) = world.alerts()
        assert "could not be compared with IBKR (3 times in a row)" in alert
        last = world.changes.last_check
        assert last is not None
        assert (last.result, last.problem) == ("not settled", alert)
        assert world.gateway.consumers == {}

    with caplog.at_level(logging.WARNING):
        run(tmp_path, body)
    assert len([record for record in caplog.records if record.levelno == logging.CRITICAL]) == 1


def test_a_check_that_works_starts_the_count_again(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        answers = iter([True, True, False, True, True, False])

        async def fail_or_not() -> None:
            if next(answers, False):
                raise IBKRError(1100, "transient", "lost")

        world.gateway.on_positions = fail_or_not
        await _ticks(world, lambda: world.gateway.calls.count("positions") >= 8)
        assert world.alerts() == []

    run(tmp_path, body)


@pytest.mark.parametrize("failure", [None, RuntimeError("send failed"), OSError("no network"), TimeoutError()])
def test_an_alarm_is_in_the_log_whether_it_can_be_sent_or_not(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: Exception | None
) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.notifier.send_alert.side_effect = failure
        world.gateway.positions = [[position_event("AAPL", 60)]]
        await world.monitor.check("running")
        assert world.held() == 60
        world.notifier.send_alert.assert_awaited_once()
        severity, event, message = world.notifier.send_alert.await_args.args
        assert (severity, event) == ("CRITICAL", "position_difference")
        assert message in caplog.text

    with caplog.at_level(logging.CRITICAL):
        run(tmp_path, body)


def test_without_a_notifier_it_is_in_the_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def body(world: World) -> None:
        _long_100(world)
        world.changes._notifier = None
        world.gateway.positions = [[position_event("AAPL", 60)]]
        await world.monitor.check("running")
        assert "The position in AAPL differs" in caplog.text

    with caplog.at_level(logging.CRITICAL):
        run(tmp_path, body)


def test_the_interval_comes_from_the_config(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        assert world.monitor._interval == world.context.config.monitoring.position_poll_interval_sec

    run(tmp_path, body)


def test_a_quantity_is_compared_exactly(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.gateway.positions = [[position_event("AAPL", 0.0001)]]
        await world.monitor.check("running")
        assert world.held("AAPL", "orphan") == Decimal("0.0001")

    run(tmp_path, body)


# ── Dry run (moved from test_position_monitor_properties.py) ─────────────


class TestDryRunDisablesMonitor:
    def test_dry_run_config_recognized(self) -> None:
        """dry_run trading mode is parsed correctly by SystemConfig."""
        from src.core.config import load_and_validate_config

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path_ = Path(tmp)
            cfg_file = tmp_path_ / "config.yaml"
            cfg_file.write_text(f"""
ibkr:
  host: "127.0.0.1"
  port: 7497
  client_id_live: 1
  client_id_paper: 2
  heartbeat_timeout_sec: 10
  outbound_msg_rate_limit: 50
  trading_mode: "dry_run"
storage:
  historical_data_path: "{(tmp_path_ / "h").as_posix()}"
  strategy_registry_db: "{(tmp_path_ / "r.sqlite").as_posix()}"
  live_state_db: "{(tmp_path_ / "l.sqlite").as_posix()}"
  audit_db: "{(tmp_path_ / "a.sqlite").as_posix()}"
  log_dir: "{(tmp_path_ / "logs").as_posix()}"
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
""")
            config = load_and_validate_config(cfg_file)
            assert config.ibkr.trading_mode == "dry_run"
