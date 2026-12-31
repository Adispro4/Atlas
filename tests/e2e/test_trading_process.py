"""Starting, stopping and halting ``live.py`` from the dashboard, as real processes with a simulated broker."""

from __future__ import annotations

import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import psutil
import pytest

from src.core.releases import open_read_only
from src.dashboard.actions import ActionRefused
from src.dashboard.own_db import OwnDatabase
from src.dashboard.portfolio_file import PortfolioFile
from src.dashboard.settings import _account
from src.dashboard.trading_process import ProcessState, TradingProcess
from tests.e2e.harness import _free_port
from tests.e2e.harness import signal as plan
from tests.e2e.live_with_sim_broker import Simulation
from tests.fake_telegram import FakeTelegram


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from src.dashboard.settings import Account
    from src.dashboard.trading_process import ProcessView
    from tests.e2e.harness import Harness

_SCRIPT = Path(__file__).with_name("live_with_sim_broker.py")
_BUY = "return {'signal': 1, 'confidence': 0.9, 'target_position_size': 10.0, 'metadata': {'stop_loss_price': 90.0, 'take_profit_price': 120.0}}"


class Pc:
    """The trading PC of the operator, with the part of the dashboard that is tested here."""

    def __init__(self, harness: Harness) -> None:
        self.harness = harness
        self.sim = Simulation(harness.folder)
        self.account: Account
        self.trading: TradingProcess

    def set_up(self) -> None:
        self.harness.portfolio_apart = True
        self.harness.config["monitoring"]["api_port"] = _free_port()
        self.harness.releases()
        _config, path = self.harness.write_config()
        self.sim.prepare(self.harness.broker)
        self.account = _account(path)
        self.trading = self.new_dashboard()

    def new_dashboard(self) -> TradingProcess:
        return TradingProcess(self.account, time_zone=ZoneInfo("Europe/London"), script=_SCRIPT)

    def until(self, state: ProcessState, seconds: float = 30) -> ProcessView:
        return self.wait(lambda: self._in(state), f"the state {state}", seconds)

    def _in(self, state: ProcessState) -> ProcessView | None:
        view = self.trading.look(fresh=True)
        return view if view.state is state else None

    def wait(self, condition: Callable[[], Any], what: str, seconds: float = 30) -> Any:
        end = time.perf_counter() + seconds
        while not (found := condition()):
            if time.perf_counter() > end:
                output = (self.account.log_dir / "start_paper.txt").read_text(encoding="utf-8")[-3000:]
                pytest.fail(f"timed out waiting for {what}: {self.trading.look(fresh=True)}\n{output}")
            time.sleep(0.1)
        return found

    def move_clock(self, text: str) -> None:
        self.harness.set_time(text)
        self.sim.set_clock(running=True)

    def held(self) -> dict[str, float]:
        """Positions that Atlas has saved."""
        with closing(open_read_only(self.account.state_db)) as connection:
            return dict(connection.execute("SELECT symbol, quantity FROM strategy_positions WHERE quantity != 0"))

    def buy(self, then: str = "2026-12-29T10:30:00") -> None:
        """Start Atlas before the open, let its morning order fill, and go on to the time *then*."""
        self.trading.start()
        self.until(ProcessState.RUNNING)
        self.wait(lambda: self.sim.call("sent") != "[]", "the order of the morning")
        self.sim.call("open_market", AAPL=101.0)
        self.wait(lambda: self.held() == {"AAPL": 10}, "the fill")
        self.move_clock(then)

    def pid(self) -> int:
        live = self.trading.look(fresh=True).live
        assert live is not None
        return live.pid

    def end(self) -> None:
        """Leave no process behind."""
        child = self.trading._child
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()


@pytest.fixture
def pc(harness: Harness) -> Iterator[Pc]:
    harness.add_strategy("trend", lambda _data: plan(10, stop=90, goal=120))
    from datetime import date

    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 28))
    harness.releases()
    harness.change_code("trend", 'raise AssertionError("no plan given for trend")', _BUY)
    pc = Pc(harness)
    pc.set_up()
    yield pc
    pc.end()


def test_a_day_with_start_restart_and_stop(pc: Pc) -> None:
    assert pc.trading.look().state is ProcessState.STOPPED
    with pytest.raises(ActionRefused, match="Trading does not run"):
        pc.trading.stop()

    pc.buy(then="2026-12-29T09:31:00")
    first = pc.pid()
    with pytest.raises(ActionRefused, match="cannot be started now. Its state is: running"):
        pc.trading.start()

    # A dashboard that was started later sees the same.
    later = pc.new_dashboard()
    assert later.look().state is ProcessState.RUNNING

    with pytest.raises(ActionRefused, match="not interrupted around a morning run. Try again after 14:40"):
        pc.trading.restart()
    pc.move_clock("2026-12-29T10:30:00")
    assert "starts again" in pc.trading.restart()
    pc.wait(lambda: (live := pc.trading.look(fresh=True).live) and live.pid != first, "the new process")
    view = pc.until(ProcessState.RUNNING)
    assert view.live is not None
    [strategy] = view.live.strategies
    assert (strategy.name, strategy.state) == ("trend", "active")
    assert [(item.symbol, item.quantity) for item in strategy.positions] == [("AAPL", "10")]
    assert view.live.last_check is not None
    assert view.live.last_check.result == "agreed"

    assert "Stops and targets stay at IBKR" in pc.trading.stop()
    assert pc.until(ProcessState.STOPPED).problem is None
    assert later.look(fresh=True).problem is None
    assert pc.held() == {"AAPL": 10}


def test_the_kill_switch_closes_everything_and_blocks_the_next_start(pc: Pc) -> None:
    pc.buy()
    pc.sim.call("close_market")  # its orders wait, so that there is time to look
    assert "closes all positions" in pc.trading.trigger_kill_switch()
    pc.until(ProcessState.CLOSING)
    pc.sim.call("open_market", AAPL=101.0)
    pc.wait(lambda: pc.held() == {}, "all positions to be closed")
    assert pc.until(ProcessState.HALTED).running is False
    child = pc.trading._child
    assert child is not None
    assert child.wait(timeout=15) == 1  # a process that lingers would hold its log and block the next start
    assert pc.account.kill_switch_file.exists()
    with pytest.raises(ActionRefused, match="by hand"):
        pc.trading.start()
    with pytest.raises(ActionRefused, match="by hand"):
        pc.trading.restart()
    assert "still" not in pc.trading.trigger_kill_switch()


def test_the_kill_switch_sends_both_messages(pc: Pc, monkeypatch: pytest.MonkeyPatch) -> None:
    telegram = FakeTelegram()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("ATLAS_TEST_TELEGRAM_URL", telegram.url)
    try:
        pc.buy()
        telegram.wait_for(1)
        pc.trading.trigger_kill_switch()
        pc.wait(lambda: pc.held() == {}, "all positions to be closed")
        pc.until(ProcessState.HALTED, seconds=60)

        summary, first, second = telegram.wait_for(3)
        time.sleep(1)  # nothing follows, such as a report of a failed start
        assert len(telegram.texts) == 3, telegram.texts
        assert summary.startswith("PAPER: Morning run")
        assert first.startswith("PAPER: KILL SWITCH\nThe kill switch was set by hand.")
        assert "cancels all orders and closes all positions now" in first
        assert second.startswith("PAPER: KILL SWITCH\n")
        assert "All positions are closed." in second
        assert {body["chat_id"] for _, body in telegram.calls} == {"42"}
    finally:
        telegram.close()


def test_the_kill_switch_without_a_trading_process(pc: Pc) -> None:
    assert "nothing is closed" in pc.trading.trigger_kill_switch()
    assert pc.trading.look(fresh=True).state is ProcessState.HALTED


def test_a_start_that_fails_says_why(pc: Pc) -> None:
    pc.harness.broker.faults.refuse_connections = True
    pc.sim.prepare(pc.harness.broker)
    pc.trading.start()
    view = pc.until(ProcessState.STOPPED)
    assert view.problem is not None
    assert "TWS does not answer" in view.problem

    pc.account.config_path.write_text("ibkr: {trading_mode: nonsense}", encoding="utf-8")
    with pytest.raises(ActionRefused, match="would not start with this config"):
        pc.trading.start()


def test_a_process_that_hangs_or_dies(pc: Pc, monkeypatch: pytest.MonkeyPatch) -> None:
    pc.buy()
    child = pc.trading._child
    assert child is not None
    launched = psutil.Process(child.pid)  # on Windows the launcher of the virtual environment, with Atlas below it
    for process in (launched, *launched.children(recursive=True)):
        process.suspend()
    try:
        assert pc.trading.look(fresh=True).state is ProcessState.RUNNING, "it may only be busy"
        pc.harness.set_time("2026-12-29T10:45:00")
        assert pc.trading.look(fresh=True).state is ProcessState.SILENT
        with pytest.raises(ActionRefused, match="does not respond"):
            pc.trading.stop()
        assert "The kill switch is on" in pc.trading.trigger_kill_switch()
        pc.account.kill_switch_file.unlink()
    finally:
        child.kill()
    view = pc.until(ProcessState.STOPPED)
    assert view.problem is not None

    # The token that the dead process left does not make the next start look like one that hangs.
    pc.trading.start()
    pc.until(ProcessState.RUNNING)


def test_a_release_is_added_and_taken_out(pc: Pc) -> None:
    database = OwnDatabase(pc.harness.folder / "dashboard.sqlite")
    file = PortfolioFile(pc.account, database)
    pc.buy()
    with pytest.raises(ActionRefused, match="still holds 10 AAPL"):
        pc.trading.remove_strategy("trend", file, file.read().stamp, "operator")
    assert "sent to IBKR" in pc.trading.client.close_position("trend", "AAPL")
    pc.wait(lambda: pc.held() == {}, "the position to be closed")
    assert "no longer in the portfolio" in pc.trading.remove_strategy("trend", file, file.read().stamp, "operator")
    assert dict(file.read().portfolio.strategies) == {}

    assert "from the next start" in file.add("trend", 0.25, file.read().stamp, "operator")
    first = pc.pid()
    pc.trading.restart()
    pc.wait(lambda: (live := pc.trading.look(fresh=True).live) and live.pid != first, "the new process")
    [strategy] = pc.until(ProcessState.RUNNING).live.strategies
    assert (strategy.name, strategy.state) == ("trend", "paused"), "it was removed by the operator"
    assert [change.what for change in database.config_changes(file.path)] == [
        "trend was added with a weight of 0.25",
        "trend was taken out",
    ]
