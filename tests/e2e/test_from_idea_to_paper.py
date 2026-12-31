"""The whole way through the pages of the dashboard: a new strategy, its tests, a release, paper trading and its result.

Everything runs as on the PC of the operator, ``research.py`` and ``live.py`` as processes of their own. Only IBKR is
simulated, and the time is that of the test.
"""

from __future__ import annotations

import os
import re
import time
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from src.backtest.sessions import sessions_of
from src.core.markets import US
from src.dashboard.app import create_app
from src.dashboard.jobs import ENDED
from src.dashboard.settings import load_settings
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from tests.e2e.harness import _free_port
from tests.e2e.live_with_sim_broker import Simulation
from tests.unit.strategy.built import CLOSE, below, side, single


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from tests.e2e.harness import Harness

_HERE = Path(__file__).parent
_IDEA = single("dip", long=side(below(CLOSE, {"type": "sma", "days": 3}), close_after=2))
_LAST_CLOSE = date(2026, 12, 28)
_HOLIDAYS = {date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25), date(2027, 1, 1)}
_WEEK = (0.985, 1.0, 1.006, 1.012, 1.016)
"""Every fifth close is a dip, after which the price rises. The last close is one."""


class Pc:
    """The PC of the operator, who uses the dashboard only."""

    def __init__(self, harness: Harness) -> None:
        self.harness = harness
        self.sim = Simulation(harness.folder)
        self._store_prices()
        self._write_config()
        self.sim.prepare(harness.broker)
        app = create_app(load_settings(harness.folder / "dashboard.yaml"))
        self.jobs = app.state.jobs
        self.jobs._script = _HERE / "research_at_test_time.py"
        self.process = app.state.dashboard.trading["paper"]
        self.process._script = _HERE / "live_with_sim_broker.py"
        self.client = TestClient(app, base_url="http://127.0.0.1:8420")
        self.headers = {"X-Atlas-Token": app.state.dashboard.token, "HX-Request": "true"}

    def _store_prices(self) -> None:
        days = sessions_of(US, date(2025, 7, 1), _LAST_CLOSE)
        ages = [len(days) - 1 - number for number in range(len(days))]
        closes = [round(100 * 1.0005**-age * _WEEK[-age % 5], 2) for age in ages]
        index = pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days])
        opens = [closes[0], *closes[:-1]]
        frame = pd.DataFrame(
            {
                "open": opens,
                "high": [max(pair) + 0.1 for pair in zip(opens, closes, strict=True)],
                "low": [min(pair) - 0.1 for pair in zip(opens, closes, strict=True)],
                "close": closes,
                "volume": 1e6,
            },
            index=index,
        )
        store = ParquetStore(self.harness.folder / "historical")
        store.write(frame, "AAPL", "STK", "1 day")
        rate = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close"), 1.25) | {"volume": 0.0}, index=index)
        store.write(rate, "GBP.USD", "CASH", "1 day")
        metadata = MetadataIndex(self.harness.folder / "historical" / "metadata.sqlite")
        metadata.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", datetime.now().astimezone())
        metadata.close()
        self.closes = closes
        broker = self.harness.broker
        broker.holidays |= _HOLIDAYS
        broker.pound_in_dollars = 1.25
        broker.add_history("AAPL", closes[-60:], _LAST_CLOSE)

    def _write_config(self) -> None:
        folder, config = self.harness.folder, self.harness.config
        for path in (_HERE.parents[1] / "src/strategy/implementations").glob("built_*.py"):
            (folder / "src/strategy/implementations" / path.name).write_bytes(path.read_bytes())
        config["backtest"] |= {
            "walk_forward_windows": 2,
            "walk_forward_tuning_ratio": 2,
            "search_processes": 1,
            "least_unseen_trades": 5,
        }
        config["monitoring"]["api_port"] = _free_port()
        config["execution"]["strategies"] = []
        self.harness.portfolio_apart = True
        self.harness.write_config()
        dashboard = {"research_config": "config.yaml", "accounts": ["config.yaml"]}
        (folder / "dashboard.yaml").write_text(yaml.safe_dump(dashboard), encoding="utf-8")

    def add_to_portfolio(self, name: str, weight: str) -> None:
        form = self.client.get("/trading/paper").text
        found = re.search(r'name="stamp" value="([^"]+)"', form)
        assert found is not None, form
        self.press("/trading/paper/add", name=name, weight=weight, stamp=found[1])
        now = datetime.now().timestamp()
        os.utime(self.harness.folder / "portfolio.yaml", (now, now))  # files have the real time, not that of the test
        self.sim.set_clock()

    def open_market(self, day: str, price: float) -> None:
        self.move_clock(f"{day}T09:30:01")
        self.sim.call("open_market", AAPL=price)

    def close_market(self, day: str, price: float) -> None:
        """Close at *price*, and let IBKR's daily bar become final."""
        self.closes.append(price)
        self.sim.call("trade", symbol="AAPL", price=price)
        self.sim.call("close_market")
        self.sim.call("add_history", symbol="AAPL", closes=self.closes[-60:], last=day)
        self.move_clock(f"{day}T16:30:00")

    def held(self) -> dict[tuple[str, str], float]:
        sql = "SELECT strategy_name, symbol, quantity FROM strategy_positions WHERE quantity != 0"
        return {(name, symbol): quantity for name, symbol, quantity in self.harness.rows("live_state", sql)}

    def signals(self) -> int:
        [(count,)] = self.harness.rows("audit", "SELECT COUNT(*) FROM strategy_signals")
        return int(count)

    def checked_days(self) -> list[str]:
        """The days that the drift check has measured."""
        sql = "SELECT session_date FROM drift_sessions WHERE begins = 0 ORDER BY id"
        return [day for (day,) in self.harness.rows("live_state", sql)]

    def page(self, address: str) -> str:
        answer = self.client.get(address)
        assert answer.status_code == 200, (address, answer.text)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", answer.text))

    def press(self, address: str, **form: Any) -> Any:
        answer = self.client.post(address, data={"confirmed": "yes"} | form, headers=self.headers)
        assert answer.status_code in (200, 204), (address, answer.text)
        return answer

    def run_job(self, address: str, **form: Any) -> str:
        """Press a button that starts a run, and return the page of the run once it has finished."""
        run = self.press(address, **form).headers["HX-Redirect"]
        number = int(run.rsplit("/", 1)[1])
        end = time.monotonic() + 240
        while self.jobs.get(number).status not in ENDED:
            assert time.monotonic() < end, self.jobs.tail(number, 30)
            self.jobs.tick()
            time.sleep(0.1)
        job = self.jobs.get(number)
        assert job.status.value == "finished", (job.error, self.jobs.tail(number, 40))
        return self.page(run)

    def wait(self, condition: Callable[[], Any], what: str, seconds: float = 30) -> Any:
        end = time.monotonic() + seconds
        while not (found := condition()):
            if time.monotonic() > end:
                output = (self.process.account.log_dir / "start_paper.txt").read_text(encoding="utf-8")[-4000:]
                pytest.fail(f"timed out waiting for {what}\n{self.page('/parts/trading/paper')}\n{output}")
            time.sleep(0.1)
        return found

    def shows(self, address: str, text: str, seconds: float = 30) -> None:
        self.wait(lambda: text in self.page(address), f"'{text}' on {address}", seconds)

    def move_clock(self, text: str) -> None:
        self.harness.set_time(text)
        self.sim.set_clock(running=True)

    def end(self) -> None:
        """Leave no process behind."""
        child = self.process._child
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()


@pytest.fixture
def pc(harness: Harness) -> Iterator[Pc]:
    pc = Pc(harness)
    yield pc
    pc.end()


def test_from_a_new_strategy_to_a_filled_order_and_its_check(pc: Pc) -> None:
    rows = pc.harness.rows

    # Build it, test it, and promote what passed.
    draft = {"definition": _IDEA, "symbol": "AAPL"}
    saved = pc.client.post("/strategies/save", json=draft, headers=pc.headers)
    assert saved.status_code == 200, saved.text
    pc.run_job("/strategies/dip/steps/start", step="cycle", until="", version="1", start="2025-08-01")
    path = pc.client.get("/parts/strategies/dip/path").text
    [run] = set(re.findall(r'href="/promote\?run=(\w+)&amp;strategy=dip"', path))
    assert "The check on unseen data passed." in path
    assert "It begins with paper trading." in path
    assert "Trades AAPL and decides after each close." in pc.page(f"/promote?run={run}&strategy=dip")
    assert "dip_aapl is now release" in pc.run_job("/promote", run=run, strategy="dip", name="dip_aapl")

    # Give it money and start, before the market opens. Its last close was a dip, so it buys.
    pc.add_to_portfolio("dip_aapl", "25")
    pc.press("/trading/paper/start")
    pc.shows("/parts/trading/paper", "dip_aapl Active Weight 25.00%")
    assert "Changes wait for a restart" not in pc.page("/parts/trading/paper")
    pc.wait(lambda: pc.sim.call("sent") != "[]", "the order of the morning")
    pc.open_market("2026-12-29", pc.closes[-1])
    pc.wait(lambda: pc.held() == {("dip_aapl", "AAPL"): 100}, "the fill")
    pc.shows("/parts/trading/paper", "AAPL 100 long at USD 98.50")
    [(release,)] = rows("audit", "SELECT DISTINCT release_id FROM strategy_signals")
    assert rows("audit", "SELECT COUNT(*) FROM order_audit WHERE order_type = 'STP'") == [(1,)]

    # After the close it is compared with its backtest, which rose about as much.
    pc.close_market("2026-12-29", 101.5)
    pc.wait(lambda: pc.checked_days() == ["2026-12-29"], "the drift check")
    path = pc.client.get("/parts/strategies/dip/path").text
    assert "It is released for trading." in path
    assert "After each close, Atlas compares it with its backtest." in path

    # It holds on the next day, and closes at the open of the day after, as in the backtest.
    pc.move_clock("2026-12-30T09:05:00")
    pc.wait(lambda: pc.signals() == 2, "the second morning run")
    pc.open_market("2026-12-30", 101.6)
    pc.close_market("2026-12-30", 102.1)
    pc.wait(lambda: len(pc.checked_days()) == 2, "the second drift check")
    pc.move_clock("2026-12-31T09:05:00")
    pc.wait(lambda: pc.signals() == 3, "the third morning run")
    pc.open_market("2026-12-31", 102.7)
    pc.wait(lambda: pc.held() == {}, "the closing order")
    pc.close_market("2026-12-31", 103.0)
    pc.wait(lambda: len(pc.checked_days()) == 3, "the third drift check")

    fills = "SELECT side, quantity, fill_price, release_id, exit_reason FROM strategy_trades ORDER BY id"
    assert rows("live_state", fills) == [
        ("BUY", 100, 98.5, release, None),
        ("SELL", 100, 102.7, release, "held for 2 trading days"),
    ]
    # Every order costs 1 dollar, a pound is 1.25 dollars, and the strategy works with a quarter of the account.
    earned = [(300 - 1) / 1.25, 60 / 1.25, (60 - 1) / 1.25]
    capital = [(100_000 + sum(earned[:day])) / 4 for day in range(3)]
    measured = rows("live_state", "SELECT daily_return, level FROM drift_sessions WHERE begins = 0 ORDER BY id")
    assert [level for _, level in measured] == [0, 0, 0]
    assert [share for share, _ in measured] == pytest.approx([a / b for a, b in zip(earned, capital, strict=True)])

    pc.press("/trading/paper/stop")
    pc.shows("/parts/trading/paper", "Atlas Stopped")
    pc.shows("/parts/overview", f"GBP {100_000 + sum(earned):,.2f}")
